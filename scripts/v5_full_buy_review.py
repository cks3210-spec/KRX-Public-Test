"""Final *research buy-review* gate. No order routing. No raw market or filing data is published.
Official annual source/price, robust comparison, bounded targeted events, and KIS risk evidence.
An approval is a dated review signal; never permission to place an order.
"""
import csv,datetime as dt,hashlib,json,os,re,urllib.parse,urllib.request
from collections import Counter,defaultdict
from decimal import Decimal as D,ROUND_HALF_UP,ROUND_FLOOR,InvalidOperation
from pathlib import Path
from v5_evaluation_scope import index,file_sha,digest,require,valid_day
from v5_full_annual_peer import REF,INDEX,STATE,read_reference,inventory_map,same_identity,cipher,DIRECT
CACHE=Path('data/v5_full_research/revisions/final_event_v1')
DOMAIN=b'KRX-V5-FINAL-EVENT-V1:'
MAX_CALLS=4
EVENT=re.compile(r'자기주식|자사주|주식소각|유상증자|무상증자|감자|주식분할|주식병합|전환사채|신주인수권|교환사채|합병|분할|주식교환|주식이전|신주발행|전환청구|전환권행사|신주인수권행사|추가상장|상장폐지|매매거래정지|거래정지|관리종목|투자경고|투자위험|투자주의환기|회생절차')
RISK_FIELDS=('iscd_stat_cls_code','temp_stop_yn','mrkt_warn_cls_code','mang_issu_cls_code','sltr_yn','invt_caful_yn','short_over_yn')

def numeric(v):
    try:
        a=D(str(v))
        return a if a.is_finite() else None
    except (InvalidOperation,ValueError,TypeError):return None

def pos(v):
    a=numeric(v);return a if a is not None and a>0 else None

def risk_check(archive,code,day):
    if not isinstance(archive,dict) or archive.get('observation_session')!=day:return 'HOLD_TRADING_RISK_EVIDENCE'
    q=archive.get('observations',{}).get(code,{})
    try:
        t=dt.datetime.fromisoformat(q['observed_at_kst'])
        if t.utcoffset()!=dt.timedelta(hours=9) or t.strftime('%Y%m%d')!=day or not dt.time(16,45)<=t.time()<dt.time(18,0):return 'HOLD_TRADING_RISK_EVIDENCE'
    except (TypeError,ValueError,KeyError):return 'HOLD_TRADING_RISK_EVIDENCE'
    z=q.get('trading_risk_flags')
    if q.get('trading_risk_source')!='KIS_INQUIRE_PRICE_KRX_J' or not isinstance(z,dict) or set(z)!=set(RISK_FIELDS):return 'HOLD_TRADING_RISK_EVIDENCE'
    if z['iscd_stat_cls_code'] not in ('00','51','52','53','54','55','57','58','59') or z['mrkt_warn_cls_code'] not in ('00','01','02','03') or any(z[k] not in ('Y','N') for k in RISK_FIELDS if k not in ('iscd_stat_cls_code','mrkt_warn_cls_code')):return 'HOLD_TRADING_RISK_EVIDENCE'
    if z['iscd_stat_cls_code'] not in ('00','55') or z['mrkt_warn_cls_code']!='00' or any(z[k]!='N' for k in RISK_FIELDS if k not in ('iscd_stat_cls_code','mrkt_warn_cls_code')):return 'HOLD_TRADING_RISK_FLAG'
    return 'VERIFIED_CLEAR_AT_REFERENCE_SESSION'

def cash_amount(rows):
    if rows is None:return None
    vals={numeric(str(r.get('thstrm_amount')).replace(',','')) for r in rows if r.get('account_id') in ('ifrs-full_CashFlowsFromUsedInOperatingActivities','ifrs_CashFlowsFromUsedInOperatingActivities') and r.get('sj_div')=='CF' and r.get('currency')=='KRW'}
    return next(iter(vals)) if len(vals)==1 and None not in vals else None

def capital_continuity(r,m):
    a=r.get('annual_basis_review',{})
    n=a.get('annual_issued_common_shares')
    c,cap=pos(m.get('TDD_CLSPRC')),pos(m.get('MKTCAP'))
    return (type(n) is int and n>0 and c is not None and cap is not None and c*D(n)==cap
        and a.get('state')=='ANNUAL_BASIS_ARITHMETIC_RESEARCH_ONLY'
        and a.get('listed_shares_from_cap_and_close')==n
        and r.get('arithmetic_source_state')=='DART_SAME_ANNUAL_BASIC_EPS_COMMON_EQUITY_SHARES_KRX_CLOSE_CAP_RECONCILED'
        and r.get('share_continuity_state') in ('ANNUAL_COMMON_KRX_ARCHIVE_CAP_AGREE_INTERIM_UNREPORTED','ANNUAL_INTERIM_CURRENT_ISSUED_COMMON_COUNTS_AGREE'))

def group_review(ref,inv,market,scope,idx):
    groups=defaultdict(list);ss=index(scope['rows'],'code');mm=index(market,'ISU_CD');ii=inventory_map(inv)
    year=ref['annual_period'][:4]
    for c,p in ref['peers'].items():
        t=ref['targets'][c];a=ii.get(c);latest=a['latest'] if a else None
        if not latest or a['correction'] or latest[1]!=p['receipt'] or latest[2]!=p['corp'] or '('+ref['annual_period']+')' not in latest[3]:continue
        if c not in mm or c not in ss or not same_identity(mm[c],t,ss[c]):continue
        close,e,b=map(pos,(mm[c]['TDD_CLSPRC'],p['eps'],p['bps']))
        if None in (close,e,b):continue
        pe=(close/e).quantize(D('.01'),rounding=ROUND_HALF_UP);pb=(close/b).quantize(D('.01'),rounding=ROUND_HALF_UP)
        if min(pe,pb)<=0:continue
        row={'code':c,'per':str(pe),'pbr':str(pb),'corroborated':False}
        z=idx.get(c,{})
        profit,eq=pos(z.get('annual_profit')),pos(z.get('equity'))
        if str(z.get('year'))==year and z.get('fs_div')=='CFS' and profit and eq:
            shares=D(t['shares']);er,br=profit/e/shares,eq/b/shares
            if 0<er<=D('1.005') and 0<br<=D('1.005'):
                row.update(corroborated=True,proxy_per=str(D(mm[c]['MKTCAP'])/profit),proxy_pbr=str(D(mm[c]['MKTCAP'])/eq))
        groups[(t['market'],t['sector'])].append(row)
    return groups

def robustness(model,target,primary,peers,annual):
    matched=[q for q in peers if q['code']!=target['code'] and q.get('corroborated') is True]
    out={'state':'HOLD_PRICE_SENSITIVITY','peer_count':sum(q['code']!=target['code'] for q in peers),'plausible_peer_count':len(matched)}
    if primary.get('state')!='PEER_RANGE_RESEARCH_ONLY':return {**out,'state':'HOLD_PRICE_MODEL'}
    if not primary.get('below_indicative_ceiling'):return {**out,'state':'HOLD_PRICE_ABOVE_LIMIT'}
    a=annual.get('accounts',{});p,b,n=map(pos,(a.get('profit'),a.get('equity'),target.get('issued_shares')))
    e,v,c,u=map(pos,(target.get('eps'),target.get('bps'),target.get('close_krw'),primary.get('indicative_price_ceiling_krw')))
    if None in (p,b,n,e,v,c,u):return {**out,'state':'HOLD_PRICE_INPUT'}
    proxies=[{'code':x['code'],'per':x['proxy_per'],'pbr':x['proxy_pbr']} for x in matched]
    proxy={**target,'eps':str(p/n),'bps':str(b/n)}
    x,y=model['estimate'](target,matched),model['estimate'](proxy,proxies)
    if x['state']!='PEER_RANGE_RESEARCH_ONLY' or y['state']!='PEER_RANGE_RESEARCH_ONLY':return out
    def low(ee,bb,rows):
        return max(model['quantile']([D(z['per']) for z in rows],D('.25'))*ee,model['quantile']([D(z['pbr']) for z in rows],D('.25'))*bb)
    ceiling=int(min(u,low(e,v,matched)*D('.95'),low(p/n,b/n,proxies)*D('.95')).to_integral_value(rounding=ROUND_FLOOR))
    if ceiling<=0:return {**out,'state':'HOLD_PRICE_INPUT'}
    return {**out,'state':'PRICE_ROBUST_RESEARCH_ONLY' if c<=ceiling else 'HOLD_PRICE_ABOVE_LIMIT','indicative_ceiling_krw':ceiling}

def event_window(interim,day):
    end={ 'q1':'0331','half':'0630','q3':'0930'}.get(interim.get('period'))
    if end is None:return None
    start=str(interim['year'])+end
    return start if start<=day else None

class EventCache:
    def __init__(self,root,key,day,hashes,persist,api_key='',fetch=None):
        self.root=root;self.key=key;self.day=day;self.hashes=hashes;self.persist=persist;self.api_key=api_key;self.calls=0;self.prior_calls=0;self.fetch=fetch
        self.folder=root/CACHE/day;self.cache_ok=True
        self.items={}
        try:
            for p in sorted(self.folder.glob('*.aes')):
                raw=p.read_bytes();h=file_sha(p);z=json.loads(cipher(key).decrypt(raw[:12],raw[12:],DOMAIN+p.stem.encode()))
                if z.get('market_date')!=day or digest(z['identity'])!=p.stem or type(z.get('calls')) is not int or not 0<=z['calls']<=MAX_CALLS:raise ValueError('INVALID_EVENT_CACHE')
                self.items[p.stem]=z;self.prior_calls+=z['calls'];self.hashes[str(p.relative_to(root))]=h
            if self.prior_calls>MAX_CALLS:raise ValueError('EVENT_CACHE_BUDGET')
        except Exception:self.cache_ok=False
    def page(self,corp,start,page):
        if self.prior_calls+self.calls>=MAX_CALLS:raise ValueError('EVENT_CALL_BUDGET')
        self.calls+=1
        if self.fetch:return self.fetch(corp,start,self.day,page)
        url='https://opendart.fss.or.kr/api/list.json?'+urllib.parse.urlencode({'crtfc_key':self.api_key,'corp_code':corp,'bgn_de':start,'end_de':self.day,'last_reprt_at':'N','page_count':100,'page_no':page})
        try:
            with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'KRX-v5-final-review'}),timeout=20) as f:raw=f.read(2_000_001)
            if len(raw)>2_000_000:raise ValueError('EVENT_RESPONSE_SIZE')
            return json.loads(raw)
        except Exception:raise ValueError('EVENT_REQUEST_FAILED') from None
    def check(self,code,corp,start,receipt):
        ident={'code':code,'corp':corp,'start':start,'receipt':receipt,'market_date':self.day};token=digest(ident)
        if not self.cache_ok:return 'HOLD_CAPITAL_EVENT_CACHE'
        if token in self.items:return self.items[token]['state']
        if not self.persist or (not self.fetch and not re.fullmatch(r'[A-Za-z0-9]{40}',self.api_key or '')):return 'HOLD_CAPITAL_EVENT_EVIDENCE'
        if self.prior_calls+self.calls>=MAX_CALLS:return 'HOLD_CAPITAL_EVENT_BUDGET'
        before=self.calls;rows=[];total=pages=None;state='HOLD_CAPITAL_EVENT_EVIDENCE'
        try:
            for page in (1,2):
                z=self.page(corp,start,page)
                if z.get('status')=='013' and page==1:
                    total=0;pages=0;break
                if z.get('status')!='000':raise ValueError('EVENT_STATUS')
                n,pg=int(z['total_count']),int(z['total_page'])
                if not (0<=n<=200 and 1<=pg<=2 and int(z['page_no'])==page and int(z['page_count'])==100):raise ValueError('EVENT_PAGINATION')
                if total is None:total,pages=n,pg
                if (total,pages)!=(n,pg):raise ValueError('EVENT_COUNTS_CHANGED')
                for x in z['list']:
                    if not (x.get('corp_code')==corp and x.get('stock_code') in (code,'',None) and re.fullmatch(r'\d{14}',x.get('rcept_no','')) and start<=x.get('rcept_dt','')<=self.day and isinstance(x.get('report_nm'),str)):raise ValueError('EVENT_IDENTITY')
                    rows.append(x)
                if page==pages:break
            if len(rows)!=total or len({x['rcept_no'] for x in rows})!=total:raise ValueError('EVENT_COVERAGE')
            # Latest linked interim report must appear if it lies within this interval.
            if start<=receipt[:8]<=self.day and receipt not in {x['rcept_no'] for x in rows}:raise ValueError('EVENT_MISSING_INTERIM_RECEIPT')
            state='HOLD_MATERIAL_CAPITAL_EVENT' if any(EVENT.search(x['report_nm']) for x in rows) else 'NO_EVENT_FOUND_IN_COMPLETE_TARGET_WINDOW'
        except Exception:state='HOLD_CAPITAL_EVENT_EVIDENCE'
        # No raw filings or credentials are persisted or printed. Cache failure as well,
        # avoiding repeated same-day calls for a candidate. Ciphertext only in public git.
        rec={'identity':ident,'market_date':self.day,'state':state,'calls':self.calls-before}
        self.folder.mkdir(parents=True,exist_ok=True);nonce=os.urandom(12)
        dest=self.folder/(token+'.aes')
        with dest.open('xb') as f:f.write(nonce+cipher(self.key).encrypt(nonce,json.dumps(rec,sort_keys=True).encode(),DOMAIN+token.encode()))
        self.items[token]=rec
        return state

def decide(*,price,capital,market_risk,event,annual_cash,interim_cash,grade,interim_unreported):
    warnings=[]
    if interim_unreported:warnings.append('INTERIM_SHARE_NUMBERS_UNREPORTED_ANNUAL_BASIS')
    if annual_cash is None or interim_cash is None:warnings.append('CASH_FLOW_FIELD_MISSING')
    elif annual_cash<=0 and interim_cash<=0:return 'HOLD_PERSISTENT_NEGATIVE_CASH_FLOW',warnings
    elif annual_cash<=0 or interim_cash<=0:warnings.append('ONE_PERIOD_NONPOSITIVE_OPERATING_CASH_FLOW')
    if grade not in ('A','B'):return 'HOLD_GRADE',warnings
    if price!='PRICE_ROBUST_RESEARCH_ONLY':return price,warnings
    if not capital:return 'HOLD_CAPITAL_CONTINUITY',warnings
    if market_risk!='VERIFIED_CLEAR_AT_REFERENCE_SESSION':return market_risk,warnings
    if event!='NO_EVENT_FOUND_IN_COMPLETE_TARGET_WINDOW':return event,warnings
    return 'BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY',warnings

def evaluate(root,scope,market,snapshot,links,peer,model,archive,key,hashes,exact_archive,persist=False,api_key=''):
    day=scope['market_date'];mm=index(market,'ISU_CD');rows={};groups={};ref=None
    if peer.get('state')=='PEER_REFERENCE_DAILY_RESEARCH_ONLY':
        try:
            ref=read_reference(root/REF,key)
            for p in (REF,STATE,INDEX):hashes[str(p)]=file_sha(root/p)
            with (root/INDEX).open(encoding='utf-8-sig',newline='') as f:idx=index(list(csv.DictReader(f)),'code')
            inv=json.loads((root/STATE).read_text());groups=group_review(ref,inv,market,scope,idx)
        except (OSError,ValueError,KeyError,TypeError,ArithmeticError):ref=None
    ev=EventCache(root,key,day,hashes,persist,api_key)
    for row in sorted(snapshot['rows'],key=lambda x:(x.get('dart_verified_research',{}).get('verified_research_grade')!='A',x['code'])):
        c=row['code'];r=row.get('dart_verified_research',{});g=r.get('verified_research_grade')
        if g not in ('A','B'):continue
        require(r.get('state') in DIRECT and row['market_date']==day and row['scope_state']=='EVALUATE_COMMON_STOCK_RESEARCH_ONLY' and r.get('buy_signal') is False,'UNSAFE_FINAL_REVIEW_SOURCE')
        z={'code':c,'grade':g,'market_date':day,'state':'HOLD_PRICE_REFERENCE','price_condition_met':False,'warning_codes':[],'investment_authorized':False,'order':False};rows[c]=z
        primary=peer.get('rows',{}).get(c,{})
        if not ref or c not in ref['targets']:continue
        if primary.get('state')!='PEER_RANGE_RESEARCH_ONLY':z['state']='HOLD_PRICE_MODEL';continue
        if not primary.get('below_indicative_ceiling'):z['state']='HOLD_PRICE_ABOVE_LIMIT';continue
        a=next((x for k,x in links['inputs'].items() if k.split(':')[0]==c and x.get('receipt')==r.get('annual_eps_receipt') and x.get('fs_div')=='CFS'),None)
        if not a or a.get('year')!=int(ref['annual_period'][:4]):z['state']='HOLD_ANNUAL_PROOF';continue
        rec=links.get('strict_ttm',{}).get(c,{}).get('receipts',[])
        cur=next((x for k,x in links['inputs'].items() if k.split(':')[0]==c and len(rec)==3 and x.get('receipt')==rec[1] and x.get('fs_div')=='CFS'),None)
        if not cur or rec[0]!=a['receipt'] or cur.get('year')!=a['year']+1:
            z['state']='HOLD_INTERIM_PROOF';continue
        ar=exact_archive(root,a,day,hashes);qr=exact_archive(root,cur,day,hashes)
        if ar is None or qr is None:z['state']='HOLD_FINANCIAL_SOURCE';continue
        t=ref['targets'][c];s=r['valuation_selection'];target={'code':c,'sector_type':'GENERAL','eps':s['eps'],'bps':s['bps'],'close_krw':mm[c]['TDD_CLSPRC'],'issued_shares':t['shares']}
        price=robustness(model,target,primary,groups.get((t['market'],t['sector']),[]),a);z['price_review']=price
        z['price_condition_met']=price['state']=='PRICE_ROBUST_RESEARCH_ONLY'
        capital=capital_continuity(r,mm[c]);risk=risk_check(archive,c,day)
        ac,qc=cash_amount(ar),cash_amount(qr)
        event='HOLD_CAPITAL_EVENT_EVIDENCE'
        start=event_window(cur,day)
        if z['price_condition_met'] and capital and risk=='VERIFIED_CLEAR_AT_REFERENCE_SESSION' and not (ac is not None and qc is not None and ac<=0 and qc<=0) and start:
            event=ev.check(c,a['corp_code'],start,cur['receipt'])
        state,warnings=decide(price=price['state'],capital=capital,market_risk=risk,event=event,annual_cash=ac,interim_cash=qc,grade=g,interim_unreported=r['state']=='DART_ANNUAL_SOURCE_RESEARCH_AB_INTERIM_UNREPORTED')
        z.update(state=state,warning_codes=warnings,trading_risk_state=risk,capital_event_state=event)
    approved=[x for x in rows.values() if x['state']=='BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY']
    summary={'schema':'FINAL_BUY_REVIEW_V1','market_date':day,'state':'EVALUATED_REFERENCE_CLOSE_ONLY','review_candidate_count':len(rows),'price_condition_count':sum(x['price_condition_met'] for x in rows.values()),'final_buy_review_count':len(approved),'approved_grade_counts':dict(Counter(x['grade'] for x in approved)),'review_states':dict(Counter(x['state'] for x in rows.values())),'warning_counts':dict(Counter(w for x in rows.values() for w in x['warning_codes'])),'targeted_event_api_calls':ev.calls,'targeted_event_api_calls_today':ev.prior_calls+ev.calls if ev.cache_ok else None,'event_cache_state':'READY' if ev.cache_ok else 'HOLD_INVALID_CACHE','investment_authorized':False,'order_enabled':False,'intraday_prices_verified':False}
    require(len(approved)<=summary['price_condition_count']<=len(rows),'FINAL_REVIEW_COUNT')
    return summary,rows

def self_test():
    day='20261223';base=dict(price='PRICE_ROBUST_RESEARCH_ONLY',capital=True,market_risk='VERIFIED_CLEAR_AT_REFERENCE_SESSION',event='NO_EVENT_FOUND_IN_COMPLETE_TARGET_WINDOW',annual_cash=D(10),interim_cash=D(10),grade='A',interim_unreported=False)
    cases=[({},'BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY'),({'interim_unreported':True},'BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY'),({'interim_cash':D(-1)},'BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY'),({'annual_cash':None},'BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY'),({'annual_cash':D(-1),'interim_cash':D(-1)},'HOLD_PERSISTENT_NEGATIVE_CASH_FLOW'),({'capital':False},'HOLD_CAPITAL_CONTINUITY'),({'price':'HOLD_PRICE_ABOVE_LIMIT'},'HOLD_PRICE_ABOVE_LIMIT'),({'market_risk':'HOLD_TRADING_RISK_EVIDENCE'},'HOLD_TRADING_RISK_EVIDENCE'),({'market_risk':'HOLD_TRADING_RISK_FLAG'},'HOLD_TRADING_RISK_FLAG'),({'event':'HOLD_MATERIAL_CAPITAL_EVENT'},'HOLD_MATERIAL_CAPITAL_EVENT'),({'event':'HOLD_CAPITAL_EVENT_EVIDENCE'},'HOLD_CAPITAL_EVENT_EVIDENCE'),({'grade':'C'},'HOLD_GRADE')]
    for patch,expected in cases:assert decide(**(base|patch))[0]==expected
    flags={k:'N' for k in RISK_FIELDS};flags.update(iscd_stat_cls_code='00',mrkt_warn_cls_code='00')
    q={'observed_at_kst':'2026-12-23T16:50:00+09:00','trading_risk_source':'KIS_INQUIRE_PRICE_KRX_J','trading_risk_flags':flags};a={'observation_session':day,'observations':{'000001':q}}
    assert risk_check(a,'000001',day)=='VERIFIED_CLEAR_AT_REFERENCE_SESSION'
    assert risk_check(a,'000001','20261224')=='HOLD_TRADING_RISK_EVIDENCE'
    assert risk_check(a,'000002',day)=='HOLD_TRADING_RISK_EVIDENCE'
    for k,v in [('mrkt_warn_cls_code','02'),('mang_issu_cls_code','Y'),('temp_stop_yn','Y'),('iscd_stat_cls_code','58')]:
        flags[k],old=v,flags[k];assert risk_check(a,'000001',day)=='HOLD_TRADING_RISK_FLAG';flags[k]=old
    flags.pop('sltr_yn');assert risk_check(a,'000001',day)=='HOLD_TRADING_RISK_EVIDENCE'
    print('FINAL_BUY_REVIEW_SELF_TEST_PASS',len(cases)+8)
if __name__=='__main__':self_test()

# The public bridge carries only this aggregate contract. Existing order flags remain false.
def validate_summary(s,day,ab_counts):
    allowed={'schema','market_date','state','review_candidate_count','price_condition_count','final_buy_review_count','approved_grade_counts','review_states','warning_counts','targeted_event_api_calls','targeted_event_api_calls_today','event_cache_state','investment_authorized','order_enabled','intraday_prices_verified'}
    if not isinstance(s,dict) or set(s)!=allowed or s.get('schema')!='FINAL_BUY_REVIEW_V1' or s.get('market_date')!=day or s.get('state') not in ('EVALUATED_REFERENCE_CLOSE_ONLY','HOLD_FINAL_REVIEW_ERROR'):raise ValueError('INVALID_FINAL_REVIEW_SCHEMA')
    if s.get('investment_authorized') is not False or s.get('order_enabled') is not False or s.get('intraday_prices_verified') is not False:raise ValueError('UNSAFE_FINAL_REVIEW')
    maps=[s.get(k) for k in ('approved_grade_counts','review_states','warning_counts')]
    if any(not isinstance(m,dict) or any(not isinstance(k,str) or not re.fullmatch('[A-Z0-9_]+',k) or type(v) is not int or v<0 for k,v in m.items()) for m in maps):raise ValueError('INVALID_FINAL_REVIEW_COUNTS')
    grade,states,warnings=maps
    if set(grade)-{'A','B'} or any(grade.get(g,0)>ab_counts.get(g,0) for g in ('A','B')):raise ValueError('INVALID_FINAL_REVIEW_GRADE')
    n,p,a,c,t=(s.get(k) for k in ('review_candidate_count','price_condition_count','final_buy_review_count','targeted_event_api_calls','targeted_event_api_calls_today'))
    if not all(type(x) is int for x in (n,p,a)) or not 0<=a<=p<=n==sum(ab_counts.values()):raise ValueError('INVALID_FINAL_REVIEW_TOTAL')
    cache=s['event_cache_state']
    if s['state']=='HOLD_FINAL_REVIEW_ERROR':
        if a!=0 or p!=0 or c is not None or t is not None or cache!='HOLD_UNKNOWN' or states.get('HOLD_FINAL_REVIEW_ERROR',0)!=n:raise ValueError('INVALID_FINAL_REVIEW_ERROR')
    elif cache=='HOLD_INVALID_CACHE':
        if c!=0 or t is not None or a!=0:raise ValueError('INVALID_FINAL_REVIEW_CACHE')
    elif cache!='READY' or not all(type(x) is int for x in (c,t)) or not 0<=c<=t<=MAX_CALLS:raise ValueError('INVALID_FINAL_REVIEW_CALLS')
    if sum(grade.values())!=a or sum(states.values())!=n or states.get('BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY',0)!=a or any(v>n for v in warnings.values()):raise ValueError('FINAL_REVIEW_TOTAL_MISMATCH')
    return s

def blocked_review(snapshot,day):
    rows={r['code']:{'code':r['code'],'grade':r['dart_verified_research']['verified_research_grade'],'market_date':day,'state':'HOLD_FINAL_REVIEW_ERROR','price_condition_met':False,'warning_codes':[],'investment_authorized':False,'order':False} for r in snapshot['rows'] if r.get('dart_verified_research',{}).get('verified_research_grade') in ('A','B')}
    n=len(rows)
    return {'schema':'FINAL_BUY_REVIEW_V1','market_date':day,'state':'HOLD_FINAL_REVIEW_ERROR','review_candidate_count':n,'price_condition_count':0,'final_buy_review_count':0,'approved_grade_counts':{},'review_states':{'HOLD_FINAL_REVIEW_ERROR':n} if n else {},'warning_counts':{},'targeted_event_api_calls':None,'targeted_event_api_calls_today':None,'event_cache_state':'HOLD_UNKNOWN','investment_authorized':False,'order_enabled':False,'intraday_prices_verified':False},rows

# Separate append-only performance observations: no retroactive entry or alteration
# of existing direct A/B cohorts. Reuse their exact temporal and snapshot contract.
FINAL_COHORT=Path('data/v5_full_research/revisions/final_buy_review_cohort_v1')
def load_review_cohorts(root,key,read_snapshot,hashes):
    from v5_full_annual_peer import validate_cohort
    out=[];seen=set()
    for p in sorted((root/FINAL_COHORT).glob('*/*.aes')):
        hashes[str(p.relative_to(root))]=file_sha(p);s=read_snapshot(p,key);rows=validate_cohort(s)
        require(s.get('approval_kind')=='FINAL_BUY_REVIEW_V1' and p.parent.name==s['snapshot_sha256'],'INVALID_FINAL_REVIEW_COHORT')
        for c in rows:
            k=s['market_date'],c;require(k not in seen,'DUPLICATE_FINAL_REVIEW_COHORT');seen.add(k)
        out.append(s)
    return out
def review_delta(snapshot,prior,result):
    from v5_full_annual_peer import validate_cohort
    from v5_full_performance_briefing import validate_snapshot
    rows=validate_snapshot(snapshot);day=snapshot['market_date'];seen={(x['market_date'],c) for x in prior for c in validate_cohort(x)}
    available=snapshot.get('available_date_kst')
    if not available:return None
    new=[]
    for c,z in sorted(result.items()):
        if z['state']!='BUY_REVIEW_APPROVED_REFERENCE_CLOSE_ONLY' or (day,c) in seen:continue
        r=rows[c]['dart_verified_research'];require(r['verified_research_grade']==z['grade'] and r['state'] in DIRECT and z['order'] is False,'INVALID_APPROVED_COHORT_SOURCE')
        new.append({'code':c,'market_date':day,'scope_state':'EVALUATE_COMMON_STOCK_RESEARCH_ONLY','research_grade':z['grade'],'final_grade':None,'source_state':r['state'],'source_row_sha256':digest(r),'final_buy_review':z})
    if not new:return None
    s={'schema':snapshot['schema'],'market_date':day,'available_date_kst':available,'scope_sha256':snapshot['scope_sha256'],'market_rows':len(new),'source_market_rows':snapshot['market_rows'],'rows':new,'research_only':True,'investment_decisions_authorized':False,'final_buy_signals':0,'final_sell_signals':0,'cohort_kind':'DART_DIRECT_AB_V1','approval_kind':'FINAL_BUY_REVIEW_V1','source_snapshot_sha256':snapshot['snapshot_sha256'],'upstream_sha256':{'final_buy_review':digest(result)}}
    s['snapshot_sha256']=digest(s);validate_cohort(s);return s
