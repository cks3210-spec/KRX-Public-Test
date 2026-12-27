"""Annual peer reference and independent direct-research cohorts. No API/order routing.
The KRX reference and per-code cohort are encrypted; public status is aggregate only.
"""
import base64,datetime as dt,json,os,zlib,re
from collections import Counter,defaultdict
from decimal import Decimal as D,ROUND_HALF_UP,ROUND_FLOOR
from pathlib import Path
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from v5_evaluation_scope import require,valid_day,digest,file_sha,index
from v5_full_performance_briefing import validate_snapshot,track
REF=Path('data/v5_full_research/revisions/annual_peer_ref_v1/reference.aes')
COHORT=Path('data/v5_full_research/revisions/direct_cohort_v1')
STATE=Path('data/v5_financial_m/filing_refresh/state.json')
INDEX=Path('data/v5_financial_m/annual_financial_index_m.csv')
DOMAIN=b'KRX-V5-ANNUAL-PEER-REFERENCE-V1';MAGIC=b'V5PEER1\x00';SEED=b'KRX-V5-ANNUAL-PEER-SEED-V1'
ELIGIBLE='EVALUATE_COMMON_STOCK_RESEARCH_ONLY';DIRECT={'DART_SOURCE_VALIDATED_RESEARCH_AB','DART_ANNUAL_SOURCE_RESEARCH_AB_INTERIM_UNREPORTED'}
MAX_REFERENCE_AGE_DAYS=90 # Conservative temporary classification/denominator refresh guard.

def cipher(key):
    require(isinstance(key,str) and re.fullmatch(r'[0-9a-fA-F]{64}',key),'PEER_REFERENCE_KEY_MISSING')
    return AESGCM(HKDF(algorithm=hashes.SHA256(),length=32,salt=None,info=DOMAIN).derive(bytes.fromhex(key)))
def decode_seed(p,key):
    require(isinstance(key,str) and re.fullmatch(r'[0-9a-fA-F]{64}',key),'PEER_SEED_KEY_MISSING')
    raw=base64.b64decode(p.read_text().strip(),validate=True)
    try:ref=json.loads(zlib.decompress(AESGCM(bytes.fromhex(key)).decrypt(raw[:12],raw[12:],SEED)))
    except Exception:raise ValueError('PEER_SEED_AUTHENTICATION_FAILED') from None
    validate_reference(ref);return ref
def validate_reference(ref):
    require(ref.get('schema')=='KRX_V5_ANNUAL_PEER_REFERENCE_V1' and ref.get('provider_method')=='KRX_DATA_MARKETPLACE_LATEST_ANNUAL_REPORT','PEER_REFERENCE_SCHEMA')
    day=valid_day(ref['anchor_date']);require(re.fullmatch(r'20\d{2}\.12',ref['annual_period']) is not None and int(ref['annual_period'][:4])<int(day[:4]),'PEER_REFERENCE_PERIOD')
    require(0<len(ref['peers'])<=len(ref['targets'])<=3500 and set(ref['peers'])<=set(ref['targets']),'PEER_REFERENCE_SCOPE')
    for c,t in ref['targets'].items():
        require(re.fullmatch(r'[A-Z0-9]{6}',c) is not None and t['market'] in ('KOSPI','KOSDAQ') and isinstance(t['sector'],str) and t['sector'] and type(t['shares']) is int and t['shares']>0 and isinstance(t['name'],str) and t['name'],'PEER_TARGET_INVALID')
    for c,p in ref['peers'].items():
        require(all(D(p[k]).is_finite() and D(p[k])>0 for k in ('eps','bps')) and re.fullmatch(r'\d{14}',p['receipt']) and p['receipt'][:8]<=day and re.fullmatch(r'\d{8}',p['corp']),'PEER_DENOMINATOR_INVALID')
    return ref

def write_reference(root,ref,key):
    validate_reference(ref);p=root/REF;p.parent.mkdir(parents=True,exist_ok=True);nonce=os.urandom(12) 
    raw=MAGIC+nonce+cipher(key).encrypt(nonce,zlib.compress(json.dumps(ref,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode(),9),DOMAIN)
    with p.open('xb') as f:f.write(raw)
def read_reference(p,key):
    raw=p.read_bytes();require(raw.startswith(MAGIC) and len(raw)>36,'PEER_REFERENCE_ARCHIVE_INVALID')
    try:ref=json.loads(zlib.decompress(cipher(key).decrypt(raw[8:20],raw[20:],DOMAIN)))
    except Exception:raise ValueError('PEER_REFERENCE_AUTHENTICATION_FAILED') from None
    return validate_reference(ref)

def inventory_map(state):
    out={}
    for v in {**state.get('annual_backfill',{}).get('events',{}),**state['receipts']}.values():
        c=v.get('stock_code');nm=v.get('report_nm','')
        if not c or '사업보고서' not in nm:continue
        s=(v['rcept_dt'],v['rcept_no'],v['corp_code'],nm,v.get('rm',''));z=out.setdefault(c,{'latest':s,'correction':False})
        if s[:2]>z['latest'][:2]:z['latest']=s
        z['correction']|=bool(re.search(r'정정|철회',nm) or '철' in str(v.get('rm','')))
    return out

def same_identity(m,t,sc):
    try:return sc['scope_state']==ELIGIBLE and m['MARKET']==t['market'] and m['ISU_NM']==t['name'] and D(m['TDD_CLSPRC'])>0 and D(m['TDD_CLSPRC'])*D(t['shares'])==D(m['MKTCAP'])
    except (KeyError,ArithmeticError,ValueError):return False

def peer_daily(root,scope,market,snapshot,links,model,key,source_hashes,ref=None):
    day=scope['market_date'];out={'state':'HOLD_PEER_REFERENCE_MISSING','anchor_date':None,'eligible_peer_rows':0,'price_states':{},'price_range_count':0,'buy_signal_count':0,'rows':{}}
    p=root/REF
    if ref is None:
        if not p.is_file():return out
        source_hashes[str(REF)]=file_sha(p)
        try:ref=read_reference(p,key)
        except (ValueError,KeyError,TypeError,ArithmeticError):return {**out,'state':'HOLD_PEER_REFERENCE_AUTHENTICATION'}
    validate_reference(ref);anchor=ref['anchor_date'];out['anchor_date']=anchor
    age=(dt.date.fromisoformat(f'{day[:4]}-{day[4:6]}-{day[6:]}')-dt.date.fromisoformat(f'{anchor[:4]}-{anchor[4:6]}-{anchor[6:]}')).days
    if not 0<=age<=MAX_REFERENCE_AGE_DAYS:return {**out,'state':'HOLD_PEER_REFERENCE_EXPIRED_OR_FUTURE'}
    if not (links.get('filing_inventory_complete') is True and links.get('filing_scanned_through')==day and not links.get('filing_refresh_error')):return {**out,'state':'HOLD_PEER_FILING_INVENTORY'}
    invp=root/STATE
    if not invp.is_file():return {**out,'state':'HOLD_PEER_FILING_STATE_MISSING'}
    source_hashes[str(STATE)]=file_sha(invp);inv=json.loads(invp.read_text(encoding='utf-8-sig'))
    if inv.get('scanned_through')!=day or inv.get('last_error') or inv.get('last_phase_errors'):return {**out,'state':'HOLD_PEER_FILING_STATE_NOT_CURRENT'}
    ii=inventory_map(inv);mm=index(market,'ISU_CD');ss=index(scope['rows'],'code');group=defaultdict(list);counts=Counter()
    for c,r in ref['peers'].items():
        t=ref['targets'][c];a=ii.get(c);latest=a['latest'] if a else None
        if not latest or a['correction'] or latest[1]!=r['receipt'] or latest[2]!=r['corp'] or '('+ref['annual_period']+')' not in latest[3]:counts['HOLD_NEW_OR_UNCERTAIN_ANNUAL_FILING']+=1;continue
        if c not in mm or c not in ss or not same_identity(mm[c],t,ss[c]):counts['HOLD_PRICE_CLASS_OR_SHARE_CHANGE']+=1;continue
        close=D(mm[c]['TDD_CLSPRC']);pe=(close/D(r['eps'])).quantize(D('.01'),rounding=ROUND_HALF_UP);pb=(close/D(r['bps'])).quantize(D('.01'),rounding=ROUND_HALF_UP)
        if pe<=0 or pb<=0:counts['HOLD_NONPOSITIVE_CALCULATED_RATIO']+=1;continue
        g=(t['market'],t['sector']);group[g].append({'code':c,'sector_id':':'.join(g),'sector_type':'GENERAL','source_kind':'KRX_ANNUAL_REFERENCE_DAILY_CALCULATED','accounting_basis':ref['annual_period']+'_ANNUAL_METADATA_CORROBORATED','market_date':day,'per':str(pe),'pbr':str(pb)});counts['DAILY_RECALCULATED']+=1
    out.update(state='PEER_REFERENCE_DAILY_RESEARCH_ONLY',eligible_peer_rows=counts['DAILY_RECALCULATED'],peer_filter_counts=dict(counts),reference_age_days=age,peer_basis_independently_reviewed=False)
    for row in snapshot['rows']:
        r=row.get('dart_verified_research',{});c=row['code'];grade=r.get('verified_research_grade')
        if grade not in ('A','B'):continue
        require(r.get('state') in DIRECT and r.get('buy_signal') is False and r.get('investment_authorized') is False,'PEER_UNSAFE_TARGET_GRADE')
        t=ref['targets'].get(c);z={'state':'HOLD_PEER_TARGET_NOT_IN_REFERENCE','buy_signal':False,'final_grade':None,'grade':grade}
        if t and c in mm and c in ss and same_identity(mm[c],t,ss[c]):
            s=r['valuation_selection'];e=D(s['eps']);b=D(s['bps']);close=D(mm[c]['TDD_CLSPRC']);g=(t['market'],t['sector']);peers=[x for x in group[g] if x['code']!=c];target={'code':c,'sector_id':':'.join(g),'sector_type':'GENERAL','source_kind':'KRX_ANNUAL_REFERENCE_DAILY_CALCULATED','accounting_basis':ref['annual_period']+'_ANNUAL_METADATA_CORROBORATED','market_date':day,'eps':str(e),'bps':str(b),'close_krw':str(close)}
            if not str(r.get('per_basis','')).startswith(ref['annual_period'][:4]+'_ANNUAL'):z['state']='HOLD_TARGET_ANNUAL_PERIOD_CHANGED'
            else:
                est=model['estimate'](target,peers);z.update(est)
                if est['state']=='PEER_RANGE_RESEARCH_ONLY':
                    low=max(model['quantile']([D(x['per']) for x in peers],D('.25'))*e,model['quantile']([D(x['pbr']) for x in peers],D('.25'))*b)
                    ceiling=min(low*D('.95'),D(r['screening_price_ceiling_krw']));z.update(price_status='CONDITIONAL_KRX_ANNUAL_PEER_BASIS_NOT_INDEPENDENTLY_REVIEWED',indicative_price_ceiling_krw=int(ceiling.to_integral_value(rounding=ROUND_FLOOR)),reference_close_krw=int(close),below_indicative_ceiling=close<=ceiling)
        out['rows'][c]=z
    out['price_states']=dict(Counter(z['state'] for z in out['rows'].values()));out['price_range_count']=out['price_states'].get('PEER_RANGE_RESEARCH_ONLY',0);return out

def validate_cohort(s):
    rows=validate_snapshot(s);require(s.get('cohort_kind')=='DART_DIRECT_AB_V1' and s.get('available_date_kst') and s.get('source_snapshot_sha256') and all(r['scope_state']==ELIGIBLE and r['research_grade'] in ('A','B') and r.get('source_state') in DIRECT for r in rows.values()),'DIRECT_COHORT_INVALID');return rows

def existing_cohorts(root,key,read_snapshot,hashes):
    out=[];seen=set()
    for p in sorted((root/COHORT).glob('*/*.aes')):
        hashes[str(p.relative_to(root))]=file_sha(p);s=read_snapshot(p,key);rows=validate_cohort(s);require(p.parent.name==s['snapshot_sha256'],'DIRECT_COHORT_PATH')
        for c in rows:
            k=(s['market_date'],c);require(k not in seen,'DUPLICATE_DIRECT_COHORT');seen.add(k)
        out.append(s)
    return out

def direct_delta(snapshot,prior,inventory,price):
    rows=validate_snapshot(snapshot);day=snapshot['market_date'];available=snapshot.get('available_date_kst');seen={(s['market_date'],c) for s in prior for c in validate_cohort(s)};new=[]
    if not inventory or not available:return None
    for c,r in sorted(rows.items()):
        x=r.get('dart_verified_research',{});g=x.get('verified_research_grade')
        if g not in ('A','B') or (day,c) in seen:continue
        require(r['scope_state']==ELIGIBLE and x['state'] in DIRECT and x['investment_authorized'] is False and x['buy_signal'] is False,'DIRECT_COHORT_SOURCE_INVALID')
        new.append({'code':c,'market_date':day,'scope_state':ELIGIBLE,'research_grade':g,'final_grade':None,'source_state':x['state'],'source_row_sha256':digest(x),'annual_peer_price_research':price.get('rows',{}).get(c)})
    if not new:return None
    s={'schema':snapshot['schema'],'market_date':day,'available_date_kst':available,'scope_sha256':snapshot['scope_sha256'],'market_rows':len(new),'source_market_rows':snapshot['market_rows'],'rows':new,'research_only':True,'investment_decisions_authorized':False,'final_buy_signals':0,'final_sell_signals':0,'cohort_kind':'DART_DIRECT_AB_V1','source_snapshot_sha256':snapshot['snapshot_sha256'],'upstream_sha256':{'dart_verified_research':snapshot['upstream_sha256']['dart_verified_research']}}
    s['snapshot_sha256']=digest(s);validate_cohort(s);return s

def cohort_path(root,s):return root/COHORT/s['snapshot_sha256']/(s['market_date']+'.aes')
def direct_track(cohorts,sessions,prices,day):
    counts=Counter();grades=Counter();horizons=defaultdict(list)
    for s in cohorts:
        grades.update(r['research_grade'] for r in validate_cohort(s).values());p=track([s],sessions,prices,day);counts.update(p['horizon_counts'])
        for r in p['rows']:
            if r['return_pct'] is not None:horizons[(r['research_grade'],r['horizon'])].append(D(r['return_pct']))
    return {'cohort_count':len(cohorts),'grade_counts':dict(grades),'horizon_counts':dict(counts),'research_stats':{f'{g}_{h}d':{'observations':len(v),'mean_pct':str((sum(v)/len(v)).quantize(D('.0001'))),'positive_count':sum(x>0 for x in v)} for (g,h),v in sorted(horizons.items())},'buy_signal_count':0}
