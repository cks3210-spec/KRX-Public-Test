"""One full-scope research pipeline. Existing sources only; no financial API.
Public output is aggregate-only. Per-stock snapshots are authenticated and encrypted.
"""
import argparse, csv, datetime as dt, gzip, json, os, re
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from v5_evaluation_scope import require, file_sha, validate_stage, index, valid_day, digest
from v5_full_financial_evaluation import load_sources, evaluate, csv_rows
from v5_full_kis_evaluation import reader, link as link_kis
from v5_full_share_evidence import plan_scope, load_cache, reusable, cooldown, CACHE_REL
from v5_full_sector_valuation import reviewed_bundle, evaluate_sector, numeric_sensitivity
from v5_full_ratio_evidence import diagnose
from v5_full_decision import decide, load_reviews
from v5_full_grade_strategy import evaluate_grade
from v5_full_performance_briefing import make_snapshot, validate_snapshot, track, briefing, positive

REL=Path('data/v5_full_research/snapshots')
MAGIC=b'V5SNAP1\x00'
DOMAIN=b'KRX-V5-FULL-RESEARCH-SNAPSHOT-V1'


def cipher(key):
    require(isinstance(key,str) and re.fullmatch(r'[a-fA-F0-9]{64}',key),'MISSING_OR_INVALID_ARCHIVE_KEY')
    return AESGCM(HKDF(algorithm=hashes.SHA256(),length=32,salt=None,info=DOMAIN).derive(bytes.fromhex(key)))


def aad(day):
    return DOMAIN+b':'+valid_day(day).encode()


def read_snapshot(p,key):
    raw=p.read_bytes();require(raw.startswith(MAGIC) and len(raw)>36,'INVALID_SNAPSHOT_ARCHIVE')
    try: s=json.loads(cipher(key).decrypt(raw[8:20],raw[20:],aad(p.stem)))
    except Exception: raise ValueError('SNAPSHOT_AUTHENTICATION_FAILED') from None
    validate_snapshot(s);require(s['market_date']==p.stem,'SNAPSHOT_DATE_MISMATCH');return s


def write_snapshot(p,s,key):
    validate_snapshot(s);require(s['market_date']==p.stem,'SNAPSHOT_DATE_MISMATCH')
    p.parent.mkdir(parents=True,exist_ok=True);nonce=os.urandom(12)
    raw=MAGIC+nonce+cipher(key).encrypt(nonce,json.dumps(s,ensure_ascii=False).encode(),aad(p.stem))
    with p.open('xb') as f:f.write(raw)


def share_coverage(scope,metrics,links,holds,entries):
    report,tasks=plan_scope(scope,metrics,links,holds);validate_stage(scope,report)
    counts=Counter(); complete=0
    for row in report['rows']:
        ids=row['task_ids']; n=sum(reusable(entries.get(t),tasks[t]) for t in ids)
        if ids and n==len(ids):complete+=1
        counts.update({'planned_tasks':len(ids),'cached_tasks':n,'pending_tasks':len(ids)-n,
                       'cached_positive_evidence_tasks':sum(reusable(entries.get(t),tasks[t]) and entries[t]['result']['state']!='HOLD_NO_WEIGHTED_ROWS' for t in ids),
                       'cached_no_weighted_rows_tasks':sum(reusable(entries.get(t),tasks[t]) and entries[t]['result']['state']=='HOLD_NO_WEIGHTED_ROWS' for t in ids),
                       'retry_cooldown_tasks':sum(cooldown(entries.get(t),tasks[t],scope['market_date']) and not reusable(entries.get(t),tasks[t]) for t in ids)})
    return {**dict(counts),'stocks_all_planned_tasks_cached':complete,'plan_states':report['counts'],
            'share_counts_independently_verified':False,'financial_api_calls':0}


def krx_close_ratio_research(scope, market, archive):
    """Hypothetical ratios at KRX close, NOT provider-reported or verified ratios.
    No input to reviewed screen, grades, valuation or trading decisions.
    """
    from decimal import Decimal as D
    from v5_evaluation_scope import validate_scope
    universe=validate_scope(scope); day=scope['market_date']; m=index(market,'ISU_CD')
    require(set(m)==set(universe) and all(r['BAS_DD']==day for r in market),'NORMALIZED_MARKET_SCOPE')
    obs=archive.get('observations',{}) if archive else {}; rows=[]
    if archive:require(archive['observation_session']==day,'NORMALIZED_ARCHIVE_DATE')
    for code,u in sorted(universe.items()):
        r={'code':code,'market_date':day,'state':u['scope_state'],'official_ratios_verified':False,'investment_authorized':False,'buy_signal':False};rows.append(r)
        if u['scope_state']!='EVALUATE_COMMON_STOCK_RESEARCH_ONLY':continue
        r['state']='HOLD_KIS_IDENTIFIER_UNSUPPORTED' if not u['numeric_provider_code'] else 'HOLD_SAME_DATE_COMPLETE_KIS_REQUIRED'
        if not u['numeric_provider_code'] or not archive or archive['state']!='KIS_BROKER_COLLECTION_COMPLETE':continue
        q=obs.get(code,{})
        try:
            t=dt.datetime.fromisoformat(q['observed_at_kst']); valid=t.utcoffset()==dt.timedelta(hours=9) and t.strftime('%Y%m%d')==day
        except (ValueError,TypeError,KeyError):valid=False
        r['state']='HOLD_OBSERVATION_DATE_OR_MISSING'
        if not valid:continue
        close=positive(m[code].get('TDD_CLSPRC')); price=positive(q.get('observed_price'))
        pe,pb,eps,bps=[positive(q.get(k)) for k in ('per','pbr','eps','bps')]
        r['state']='HOLD_NONPOSITIVE_OR_MISSING_INPUT'
        if None in (close,price,pe,pb,eps,bps):continue
        r['state']='HOLD_BROKER_ARITHMETIC_MISMATCH'
        if abs(pe*eps/price-1)>D('.05') or abs(pb*bps/price-1)>D('.05'):continue
        r.update(state='KRX_CLOSE_RATIO_HYPOTHESIS_ONLY',price_matches_krx=price==close,
                 calculated_per_at_krx_close=str(close/eps),calculated_pbr_at_krx_close=str(close/bps))
    out={'market_date':day,'scope_sha256':scope['scope_sha256'],'rows':rows,'investment_decisions_authorized':False,'final_buy_signals':0}
    out['counts']=validate_stage(scope,out)
    out['mismatched_price_hypotheses']=sum(r['state']=='KRX_CLOSE_RATIO_HYPOTHESIS_ONLY' and not r['price_matches_krx'] for r in rows)
    return out


def run_stages(scope,metrics,links,holds,market,model,archive,reviewed,review_state,entries,source_hashes=None,reviews=None,available_date=None):
    financial=evaluate(scope,metrics,links,holds)
    financial['source_sha256']=source_hashes or {}
    kis=link_kis(scope,financial,market,archive,model['sector_name'])
    share=share_coverage(scope,metrics,links,holds,entries)
    ratio=diagnose(scope,financial,kis,metrics,links,holds,market,archive,entries)
    sector=evaluate_sector(scope,financial,kis,market,reviewed,review_state,model)
    sensitivity=numeric_sensitivity(scope,financial,kis,ratio,market,links,archive,reviewed,model)
    grade=evaluate_grade(scope,financial,sector,market,metrics,links)
    decision=decide(scope,financial,kis,ratio,grade,sensitivity,market,links,metrics,holds,archive,entries,reviews or {},model)
    snapshot=make_snapshot(scope,financial,kis,sector,grade)
    normalized=krx_close_ratio_research(scope,market,archive)
    normalized_rows=index(normalized['rows'],'code')
    snapshot['available_date_kst']=available_date or scope['market_date']
    require(valid_day(snapshot['available_date_kst'])>=scope['market_date'],'INVALID_AVAILABILITY_DATE')
    decisions=index(decision['rows'],'code')
    # Conditional ranges stay in the authenticated encrypted snapshot only.
    sens=index(sensitivity['rows'],'code')
    for row in snapshot['rows']:
        row['reviewed_screen']=decisions[row['code']]
        # Only encrypted snapshot; never used by decision paths.
        row['krx_close_ratio_research']=normalized_rows[row['code']]
        v=sens[row['code']]
        row['valuation_sensitivity']={k:v[k] for k in ('state','peer_count','hypothesis','conditional_range_krw') if k in v}
    snapshot['upstream_sha256']['valuation_sensitivity']=digest(sensitivity)
    snapshot['upstream_sha256']['krx_close_ratio_research']=digest(normalized)
    snapshot['upstream_sha256']['reviewed_screen']=digest(decision)
    snapshot['snapshot_sha256']=digest({k:v for k,v in snapshot.items() if k!='snapshot_sha256'})
    validate_snapshot(snapshot)
    return snapshot,share,{'financial':financial['counts'],'annual_link_diagnostics':financial['annual_link_diagnostic_counts'],'annual_link_diagnostic_rows':financial['annual_link_diagnostic_rows'],'kis':kis['counts'],'krx_close_ratio_research':normalized['counts'],'krx_close_mismatch_research_hypotheses':normalized['mismatched_price_hypotheses'],'sector':sector['counts'],'grade':grade['counts'],'ratio_evidence':ratio['counts'],'ratio_numeric_matches':ratio['numeric_match_counts'],'valuation_sensitivity':sensitivity['counts'],'reviewed_screen':decision['counts'],'reviewed_screen_grade_counts':decision['reviewed_screen_counts']}


def sessions_between(start,end):
    import exchange_calendars as xc
    start=dt.datetime.strptime(start,'%Y%m%d').date();end=dt.datetime.strptime(end,'%Y%m%d').date()
    cal=xc.get_calendar('XKRX',start=str(start-dt.timedelta(days=10)),end=str(end+dt.timedelta(days=10)))
    return [x.strftime('%Y%m%d') for x in cal.sessions if start<=x.date()<=end]


def history(root,day,market,snapshots):
    """Research-only rolling prices, never impute missing prices; archived official CSVs take precedence."""
    wanted={r['code'] for s in snapshots for r in s['rows'] if r['research_grade'] in ('A','B')}
    earliest=min([day]+[s['market_date'] for s in snapshots]);sessions=sessions_between(earliest,day)
    require(day in sessions,'NON_SESSION_MARKET_DATE');allowed=set(sessions)
    p=root/'data/daily_70d.csv.gz';prices={};source={};seen=set()
    if p.is_file():
        source[str(p.relative_to(root))]=file_sha(p)
        with gzip.open(p,'rt',encoding='utf-8-sig',newline='') as f:
            rd=csv.DictReader(f);fields=rd.fieldnames or []
            df=next((x for x in ('BAS_DD','date','Date') if x in fields),None);cf=next((x for x in ('ISU_CD','code','Code') if x in fields),None);pf=next((x for x in ('TDD_CLSPRC','close','Close') if x in fields),None)
            require(df and cf and pf,'HISTORY_SCHEMA')
            for r in rd:
                d=valid_day(r[df].replace('-',''));require(d<=day,'FUTURE_HISTORY_DATE');seen.add(d)
                if r[cf] not in wanted or d not in allowed:continue
                v=positive(r[pf]);k=(r[cf],d)
                if v is None:continue
                require(k not in prices or prices[k]==v,'HISTORY_PRICE_CONFLICT');prices[k]=v
    # Rolling history can lag; exact-day live closes and official archives fill available sessions.
    for d in sessions:
        ap=root/'data/v5_official_market_archive'/f'{d}.csv'
        if not ap.is_file():continue
        source[str(ap.relative_to(root))]=file_sha(ap);rr=csv_rows(ap)
        require(all(r['BAS_DD']==d for r in rr),'OFFICIAL_ARCHIVE_DATE_MISMATCH')
        for c,r in index(rr,'ISU_CD').items():
            if c not in wanted:continue
            v=positive(r.get('TDD_CLSPRC'));k=(c,d)
            if v is None:continue
            require(k not in prices or prices[k]==v,'ARCHIVE_HISTORY_CONFLICT');prices[k]=v
    for r in market:
        if r['ISU_CD'] not in wanted:continue
        v=positive(r.get('TDD_CLSPRC'));k=(r['ISU_CD'],day)
        if v is None:continue
        require(k not in prices or prices[k]==v,'LATEST_HISTORY_CONFLICT');prices[k]=v
    return sessions,prices,{'rolling_history_latest':max(seen) if seen else None,'source_sha256':source,'independent_price_provenance_verified':False}


def reconcile_delayed_scope(root,day,market,archive):
    """Validate coverage of an immutable stale-scope capture, in memory only.

    A successful reconciliation is coverage evidence, never verification of
    the accounting basis, ratios, security class or investment suitability.
    Any new/removed/renamed numeric security or invalid observation stays partial.
    """
    result={'state':'NOT_STALE_SCOPE_CAPTURE','source_state':archive.get('state') if archive else None,
            'market_date':day,'api_calls':0,'official_ratios_verified':False}
    if not archive or archive.get('scope_capture_state')!='STALE_VERIFIED_UNIVERSE_RESEARCH_ONLY':return archive,result
    result['state']='HOLD_STALE_SCOPE_UNRECONCILED'
    ref=archive.get('universe_reference_date','');prev=archive.get('expected_previous_session','')
    result.update(universe_reference_date=ref,expected_previous_session=prev)
    def hold(reason):
        return archive,{**result,'reason':reason}
    if not (archive.get('state')=='KIS_BROKER_PARTIAL_CHECKPOINT' and archive.get('observation_session')==day
            and archive.get('scope_capture_complete') is True and archive.get('failed_codes')==0 and not archive.get('stop_reason')
            and isinstance(ref,str) and isinstance(prev,str) and re.fullmatch(r'20\d{6}',ref) and re.fullmatch(r'20\d{6}',prev) and ref<prev<day):return hold('CAPTURE_INCOMPLETE_OR_INVALID')
    # Verify actual exchange sessions, not calendar-day arithmetic or the
    # producer's assertion alone. Fail closed on an invalid or stale calendar.
    try:
        if sessions_between(ref,day)!=[ref,prev,day]:return hold('REFERENCE_SESSION_SEQUENCE_MISMATCH')
    except (ValueError,TypeError,OverflowError):return hold('REFERENCE_SESSION_SEQUENCE_INVALID')
    base=root/'data/v5_official_market_archive'; source=base/f'{ref}.csv'; current=base/f'{day}.csv'
    if not source.is_file() or not current.is_file():return hold('OFFICIAL_ARCHIVE_MISSING')
    if file_sha(source)!=archive.get('reference_archive_sha256'):return hold('REFERENCE_ARCHIVE_HASH_MISMATCH')
    def scope_identity(rows,date):
        ids={}; numeric={}
        for r in rows:
            c=r.get('ISU_CD'); m=r.get('MARKET'); n=r.get('ISU_NM')
            if not (r.get('BAS_DD')==date and isinstance(c,str) and re.fullmatch(r'[A-Z0-9]{6}',c) and m in ('KOSPI','KOSDAQ') and isinstance(n,str) and n.strip() and c not in ids):return None
            ids[c]=(m,n.strip())
            if re.fullmatch(r'\d{6}',c):numeric[c]=ids[c]
        return (ids,numeric) if numeric else None
    before=scope_identity(csv_rows(source),ref); official=scope_identity(csv_rows(current),day); latest=scope_identity(market,day)
    if before is None or official is None or latest!=official:return hold('OFFICIAL_SCOPE_IDENTITY_INVALID')
    old_ids,old_numeric=before; new_ids,new_numeric=official;obs=archive.get('observations')
    result.update(source_archive_sha256=file_sha(source),official_archive_sha256=file_sha(current),
                  source_numeric_rows=len(old_numeric),official_numeric_rows=len(new_numeric),
                  missing_numeric_codes=len(set(new_numeric)-set(old_numeric)),extra_numeric_codes=len(set(old_numeric)-set(new_numeric)),
                  changed_numeric_identities=sum(old_numeric[c]!=new_numeric[c] for c in set(old_numeric)&set(new_numeric)))
    if old_numeric!=new_numeric:return hold('NUMERIC_UNIVERSE_CHANGED')
    if not (isinstance(obs,dict) and set(obs)==set(new_numeric) and archive.get('market_rows')==len(old_ids)
            and archive.get('eligible_code_rows')==archive.get('requested')==archive.get('successful_quotes')==len(new_numeric)):
        return hold('OBSERVATION_COVERAGE_MISMATCH')
    for q in obs.values():
        try:
            t=dt.datetime.fromisoformat(q['observed_at_kst'])
            valid=t.utcoffset()==dt.timedelta(hours=9) and t.strftime('%Y%m%d')==day
        except (KeyError,ValueError,TypeError,AttributeError):valid=False
        if not valid or q.get('ratio_effective_date_verified') is not False or q.get('official_krx_per_pbr_verified') is not False:return hold('OBSERVATION_DATE_OR_PROVENANCE_INVALID')
    # Do not edit the authenticated archive or claim any ratio/close match.
    # Downstream arithmetic and independently reviewed evidence gates remain unchanged.
    result['state']='RECONCILED_EXACT_NUMERIC_UNIVERSE_RESEARCH_ONLY'
    return {**archive,'state':'KIS_BROKER_COLLECTION_COMPLETE','original_capture_state':archive['state'],'scope_reconciliation_state':result['state']},result


def run(root,out,persist=False):
    root=root.resolve();scope,metrics,links,holds,hashes_=load_sources(root);day=scope['market_date']
    market=csv_rows(root/'data/latest.csv');model=reader(root);key=os.environ.get('KIS_DATA_ARCHIVE_KEY','')
    p=root/'data/v5_kis_valuation/sessions'/day/'observations.aes';archive=None
    if p.is_file():archive=model['load_broker'](p,day,key)
    archive,kis_reconciliation=reconcile_delayed_scope(root,day,market,archive)
    cache=root/CACHE_REL;entries=load_cache(cache,key) if cache.is_file() else {}
    reviewed,state,_=reviewed_bundle(root,day)
    reviews,review_status=load_reviews(root,day,key)
    available_date=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime('%Y%m%d')
    snapshot,share,counts=run_stages(scope,metrics,links,holds,market,model,archive,reviewed,state,entries,hashes_,reviews,available_date)
    folder=root/REL;previous=[]
    for p in sorted(folder.glob('*.aes')):
        require(valid_day(p.stem)<=day,'FUTURE_SNAPSHOT');previous.append(read_snapshot(p,key))
    existing=next((s for s in previous if s['market_date']==day),None)
    complete=archive is not None and archive['state']=='KIS_BROKER_COLLECTION_COMPLETE'
    inventory=links.get('filing_inventory_complete') is True
    persist_state='HOLD_SAME_DATE_COMPLETE_KIS_REQUIRED';save=False
    if existing:
        persist_state='EXISTING_SNAPSHOT_REUSED' if existing['snapshot_sha256']==snapshot['snapshot_sha256'] else 'FIRST_SNAPSHOT_PRESERVED_CURRENT_DIFFERS'
    elif complete and inventory:
        previous.append(snapshot);persist_state='NEW_SNAPSHOT_READY' if persist else 'NEW_SNAPSHOT_NOT_PERSISTED';save=persist
    if not inventory and not existing:persist_state='HOLD_FILING_INVENTORY_INCOMPLETE'
    sessions,prices,hist=history(root,day,market,previous)
    performance=track(previous,sessions,prices,day)
    report=briefing(scope,snapshot,performance)
    report.update(state='FULL_SCOPE_RESEARCH_ONLY',same_date_complete_kis=complete,share_evidence=share,stage_counts=counts,
                  snapshot_state=persist_state,history=hist,financial_api_calls=0,review_state=review_status,
                  reviewed_screen_grade_counts=counts['reviewed_screen_grade_counts'],
                  reviewed_screen_count=sum(counts['reviewed_screen_grade_counts'].values()),
                  blockers=['KIS accounting basis, common-share amounts and corporate actions remain independently unreviewed',
                            'Reviewed screen requires external independently reviewed evidence; no automated investment authorization'],
                  source_sha256=hashes_)
    eligible={r['code'] for r in scope['rows'] if r['scope_state']=='EVALUATE_COMMON_STOCK_RESEARCH_ONLY'}
    counts['latest_interim_growth_research']=dict(Counter(r.get('latest_interim_growth_state') or 'HOLD_INTERIM_METRICS_NOT_AVAILABLE' for r in metrics if r['code'] in eligible))
    report['kis_scope_reconciliation']=kis_reconciliation
    if kis_reconciliation['state']=='HOLD_STALE_SCOPE_UNRECONCILED':report['blockers'].append('KIS delayed-scope capture not reconciled; no complete coverage claim')
    report['filing_inventory_complete']=inventory
    report['filing_scanned_through']=links.get('filing_scanned_through')
    if not inventory:report['blockers'].append('Filing inventory incomplete or unknown; saved-receipt research only; no new selection snapshot')
    require(all(file_sha(root/rel)==h for rel,h in {**hashes_,**hist['source_sha256']}.items()),'SOURCE_CHANGED')
    if save:write_snapshot(folder/f'{day}.aes',snapshot,key);report['snapshot_state']='NEW_SNAPSHOT_ENCRYPTED'
    # The first cohort is immutable; subsequent research revisions are separately encrypted.
    if persist and complete and inventory:
        revision=root/'data/v5_full_research/revisions'/snapshot['snapshot_sha256']/f'{day}.aes'
        if not revision.exists():write_snapshot(revision,snapshot,key)
        else:require(read_snapshot(revision,key)==snapshot,'REVISION_CONFLICT')
    out.mkdir(parents=True,exist_ok=True);(out/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False))


def delayed_scope_self_test():
    from copy import deepcopy
    fields=['BAS_DD','ISU_CD','ISU_NM','MARKET','TDD_CLSPRC']
    with TemporaryDirectory() as d:
        root=Path(d);base=root/'data/v5_official_market_archive';base.mkdir(parents=True)
        day,prev,ref='20261211','20261210','20261209'
        def rows(date):
            return [dict(zip(fields,[date,'000001','fixture A','KOSPI','1000'])),
                    dict(zip(fields,[date,'000002','fixture B','KOSDAQ','1000']))]
        def save(date,rs):
            with (base/f'{date}.csv').open('w',encoding='utf-8',newline='') as f:
                w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rs)
        old=rows(ref);now=rows(day);save(ref,old);save(day,now)
        a={'state':'KIS_BROKER_PARTIAL_CHECKPOINT','scope_capture_state':'STALE_VERIFIED_UNIVERSE_RESEARCH_ONLY',
           'observation_session':day,'expected_previous_session':prev,'universe_reference_date':ref,
           'scope_capture_complete':True,'failed_codes':0,'stop_reason':'','market_rows':2,'eligible_code_rows':2,
           'requested':2,'successful_quotes':2,'reference_archive_sha256':file_sha(base/f'{ref}.csv'),
           'observations':{r['ISU_CD']:{'observed_at_kst':'2026-12-11T16:50:00+09:00','ratio_effective_date_verified':False,'official_krx_per_pbr_verified':False} for r in now}}
        original=deepcopy(a)
        def check(capture,expected,market=None):
            got,proof=reconcile_delayed_scope(root,day,now if market is None else market,capture)
            if expected=='PASS':
                assert proof['state']=='RECONCILED_EXACT_NUMERIC_UNIVERSE_RESEARCH_ONLY' and got['state']=='KIS_BROKER_COLLECTION_COMPLETE'
            else:
                assert got==capture and proof.get('reason')==expected,(proof,expected)
            assert proof['official_ratios_verified'] is False
        check(a,'PASS');assert a==original
        check({**a,'scope_capture_complete':False},'CAPTURE_INCOMPLETE_OR_INVALID')
        check({**a,'failed_codes':1},'CAPTURE_INCOMPLETE_OR_INVALID')
        check({**a,'stop_reason':'TIME_BUDGET'},'CAPTURE_INCOMPLETE_OR_INVALID')
        check({**a,'observation_session':prev},'CAPTURE_INCOMPLETE_OR_INVALID')
        check({**a,'expected_previous_session':'20261208'},'CAPTURE_INCOMPLETE_OR_INVALID')
        check({**a,'universe_reference_date':'20261207'},'REFERENCE_SESSION_SEQUENCE_MISMATCH')
        check({**a,'reference_archive_sha256':'wrong'},'REFERENCE_ARCHIVE_HASH_MISMATCH')
        check({**a,'successful_quotes':1},'OBSERVATION_COVERAGE_MISMATCH')
        check({**a,'observations':{'000001':a['observations']['000001']}},'OBSERVATION_COVERAGE_MISMATCH')
        x=deepcopy(a);x['observations']['000001']['observed_at_kst']='2026-12-12T00:01:00+09:00';check(x,'OBSERVATION_DATE_OR_PROVENANCE_INVALID')
        x=deepcopy(a);x['observations']['000001']['official_krx_per_pbr_verified']=True;check(x,'OBSERVATION_DATE_OR_PROVENANCE_INVALID')
        x=deepcopy(now);x[0]['ISU_NM']='Changed';save(day,x);check(a,'NUMERIC_UNIVERSE_CHANGED',x)
        save(day,now);check(a,'OFFICIAL_SCOPE_IDENTITY_INVALID',now[:1])
        (base/f'{day}.csv').unlink();check(a,'OFFICIAL_ARCHIVE_MISSING');save(day,now)
        assert reconcile_delayed_scope(root,day,now,None)[1]['state']=='NOT_STALE_SCOPE_CAPTURE'
    print('DELAYED_SCOPE_RECONCILIATION_SELF_TEST_PASS 16')


def self_test(root):
    delayed_scope_self_test()
    from v5_evaluation_scope import build_scope
    day='20261126';codes=[str(i).zfill(6) for i in range(1,11)]
    market=[{'ISU_CD':c,'BAS_DD':day,'MKTCAP':'1' if i==9 else '100000000000','MARKET':'KOSPI','TDD_CLSPRC':'1000'} for i,c in enumerate(codes)]
    cl={'market_date':day,'row_count':len(codes),'rows':[{'ISU_SRT_CD':c,'market':'KOSPI','KIND_STKCERT_TP_NM':'보통주','SECUGRP_NM':'주권'} for c in codes]}
    scope=build_scope(day,market,cl);metrics=[];inputs={};decisions={};strict={}
    for c in codes:
        base={'corp_code':'12345678','fs_div':'CFS'};rec=['20260319000001','20261113000001','20251113000001']
        for y,p,r,ac in [(2025,'annual',rec[0],{'profit':100,'assets':1500,'liabilities':500,'equity':950,'previous_equity':900}),(2026,'q3',rec[1],{'profit':90}),(2025,'q3',rec[2],{'profit':70})]:
            k=f'{c}:{y}:{p}';inputs[k]={**base,'year':y,'period':p,'receipt':r,'amount_basis':'ANNUAL' if p=='annual' else 'CUMULATIVE_INTERIM_IS_CIS','accounts':ac};decisions[k]={**base,'year':y,'period':p,'receipt':r}
        strict[c]={'fs_div':'CFS','receipts':rec,'ttm_profit':120}
        metrics.append({**base,'code':c,'market_date':day,'year':'2025','annual_receipt':rec[0],'annual_source':'RECEIPT_BOUND_ARCHIVE_RESEARCH_ONLY','ttm_state':'RECEIPT_BOUND_CUMULATIVE_RESEARCH_ONLY','ttm_owner_profit_krw':'120','investment_authorized':'NO','financial_disclosure_asof_verified':'NO','operating_profit_source':'RECEIPT_BOUND_ANNUAL','revenue_yoy_pct':'10','owner_profit_yoy_pct':'10','operating_profit_yoy_pct':'10','annual_owner_roe_pct':'10','operating_margin_pct':'10','liabilities_to_total_equity_pct':'50'})
    links={'inputs':inputs,'decisions':decisions,'strict_ttm':strict}
    q={'observed_price':'1000','per':'10','pbr':'1','eps':'100','bps':'1000','sector_name_kis':'fixture','observed_at_kst':'2026-11-26T16:50:00+09:00'}
    archive={'observation_session':day,'state':'KIS_BROKER_COLLECTION_COMPLETE','observations':{c:q for c in codes}}
    model=reader(root);snap,share,counts=run_stages(scope,metrics,links,[],market,model,archive,[],'MISSING',{})
    assert len(validate_snapshot(snap))==10
    assert counts['annual_link_diagnostics']=={} and counts['annual_link_diagnostic_rows']==0
    assert share['planned_tasks']==36 and share['pending_tasks']==36
    assert counts['kis']['KIS_PROVISIONAL_LINK_RESEARCH_ONLY']==9
    from copy import deepcopy
    ar=deepcopy(archive);ar['observations'][codes[0]]={**q,'observed_price':'1100','per':'11','pbr':'1.1'}
    h=krx_close_ratio_research(scope,market,ar);r=index(h['rows'],'code')[codes[0]]
    assert r['state']=='KRX_CLOSE_RATIO_HYPOTHESIS_ONLY' and r['calculated_per_at_krx_close']=='10' and r['price_matches_krx'] is False
    assert h['mismatched_price_hypotheses']==1 and not r['official_ratios_verified'] and not r['buy_signal']
    _,_,c2=run_stages(scope,metrics,links,[],market,model,ar,[],'MISSING',{})
    assert c2['kis']['HOLD_CLOSE_MISMATCH']==1 and c2['reviewed_screen_grade_counts']=={}
    ar['observations'][codes[0]]['per']='99';assert index(krx_close_ratio_research(scope,market,ar)['rows'],'code')[codes[0]]['state']=='HOLD_BROKER_ARITHMETIC_MISMATCH'
    ar['state']='KIS_BROKER_PARTIAL_CHECKPOINT';assert krx_close_ratio_research(scope,market,ar)['counts']['HOLD_SAME_DATE_COMPLETE_KIS_REQUIRED']==9
    print('KRX_CLOSE_RESEARCH_SELF_TEST_PASS 5')
    assert counts['ratio_evidence']['HOLD_SHARE_OR_POSITIVE_FINANCIAL_INPUT_MISSING']==9
    assert counts['sector']['HOLD_SECTOR_OR_RATIO_EVIDENCE']==9
    assert all(r['final_grade'] is None for r in snap['rows'])
    missing,_,ct=run_stages(scope,metrics,links,[],market,model,None,[],'MISSING',{})
    assert ct['kis']['WAIT_FOR_SAME_DATE_KIS_ARCHIVE']==9
    p=track([snap],[day],{},day);assert briefing(scope,snap,p)['final_ab_count']==0
    with TemporaryDirectory() as d:
        path=Path(d)/f'{day}.aes';write_snapshot(path,snap,'01'*32);assert read_snapshot(path,'01'*32)==snap
        try:read_snapshot(path,'02'*32)
        except ValueError:pass
        else:raise AssertionError('WRONG_KEY_ACCEPTED')
    print('FULL_PIPELINE_INTEGRATION_SELF_TEST_PASS 9')
    from v5_full_ratio_evidence import diagnose
    from copy import deepcopy
    model=reader(root); financial=evaluate(scope,metrics,links,[]); kis=link_kis(scope,financial,market,archive,model['sector_name'])
    plan,tasks=plan_scope(scope,metrics,links,[]); entries={}
    for tid,t in tasks.items():
        if t['kind']=='weighted': result={'state':'WEIGHTED_ROWS_UNREVIEWED','receipt':t['receipt'],'xml_parse_errors':0,'rows':[{'receipt':t['receipt'],'numeric_cells':[{'value':1}]}]}
        else: result={'state':'ENDING_COMMON_SHARE_CANDIDATE','receipt':t['receipt'],'equity_date':'2026-09-30','ending_common_shares':1}
        entries[tid]={'task':t,'result':result}
    for c in codes: links['inputs'][f'{c}:2026:q3']['accounts']['equity']=1000
    def run(e=entries,ar=archive):
        k=link_kis(scope,financial,market,ar,model['sector_name'])
        return diagnose(scope,financial,k,metrics,links,[],market,ar,e)
    r=run(); assert r['counts']['NUMERIC_MATCH_BASIS_UNREVIEWED']==9
    assert r['numeric_match_counts']=={'annual_eps_numeric_match':9,'ttm_eps_numeric_match':0,'bps_numeric_match':9}
    assert all(not x['official_ratios_verified'] for x in r['rows'])
    assert r['counts']['EXCLUDED_MARKET_CAP']==1
    e=deepcopy(entries)
    for v in e.values():
        if v['task']['kind']=='weighted':v['result']['rows'][0]['numeric_cells'].append({'value':2})
    assert run(e)['counts']['HOLD_SHARE_OR_POSITIVE_FINANCIAL_INPUT_MISSING']==9
    assert run({})['counts']['HOLD_SHARE_OR_POSITIVE_FINANCIAL_INPUT_MISSING']==9
    e=deepcopy(entries)
    for v in e.values():
        if v['task']['kind']=='ending':v['result']['ending_common_shares']=2
    assert run(e)['counts']['HOLD_NUMERIC_MISMATCH_OR_UNREVIEWED_BASIS']==9
    e=deepcopy(entries)
    for v in e.values():
        if v['task']['kind']=='ending':v['result']['equity_date']='2025-12-31'
    assert run(e)['numeric_match_counts']['bps_numeric_match']==0
    a=deepcopy(archive)
    for q in a['observations'].values():q['eps']='120';q['per']='8.333333333'
    assert run(entries,a)['numeric_match_counts']['ttm_eps_numeric_match']==9
    assert run(entries,a)['numeric_match_counts']['annual_eps_numeric_match']==0
    print('RATIO_EVIDENCE_FIXTURE_ASSERTIONS_PASS 10')
    # Same-period numeric sensitivity: eight *other* companies, not an approval.
    def sensitivity(rr=r,ar=archive,reviewed=()):
        kk=link_kis(scope,financial,market,ar,model['sector_name'])
        return numeric_sensitivity(scope,financial,kk,rr,market,links,ar,list(reviewed),model)
    v=sensitivity(); assert v['counts']['SENSITIVITY_RANGE_RESEARCH_ONLY']==9
    assert v['rows'][0]['peer_count']==8 and v['rows'][0]['conditional_range_krw']=={'low':'1000','mid':'1000','high':'1000'}
    assert v['verified_fair_prices']==0 and all(not x['buy_signal'] for x in v['rows'])
    r2=deepcopy(r);r2['rows'][0]['ttm_eps_numeric_match']=True
    assert sensitivity(r2)['counts']['HOLD_SENSITIVITY_AMBIGUOUS_EPS_BASIS']==1
    assert sensitivity(r2)['counts']['HOLD_INSUFFICIENT_COMPARABLE_PEERS']==8
    a2=deepcopy(archive);a2['observations'][codes[0]]={**a2['observations'][codes[0]],'sector_name_kis':'은행'}
    assert sensitivity(ar=a2)['counts']['HOLD_SPECIAL_SECTOR_MODEL_REQUIRED']==1
    assert sensitivity(reviewed=[{'code':codes[0],'sector_type':'FINANCIAL'}])['counts']['HOLD_SPECIAL_SECTOR_MODEL_REQUIRED']==1
    assert sensitivity(ar=None)['counts']['HOLD_SENSITIVITY_NUMERIC_EVIDENCE']==9
    snap2,_,ct2=run_stages(scope,metrics,links,[],market,model,archive,[],'MISSING',entries)
    assert ct2['valuation_sensitivity']['SENSITIVITY_RANGE_RESEARCH_ONLY']==9 and snap2['rows'][0]['valuation_sensitivity']['conditional_range_krw']['mid']=='1000'
    assert briefing(scope,snap2,track([snap2],[day],{},day))['final_ab_count']==0
    print('VALUATION_SENSITIVITY_FIXTURE_ASSERTIONS_PASS 10')
    # A positive reviewed-screen path is tested only with synthetic evidence, never live attestations.
    from v5_full_decision import decide, REVIEW_FIELDS
    from v5_full_grade_strategy import evaluate_grade
    from v5_full_sector_valuation import evaluate_sector
    se=evaluate_sector(scope,financial,kis,market,[],'MISSING',model)
    gr=evaluate_grade(scope,financial,se,market,metrics,links)
    for row in gr['rows']:
        if row['code'] in codes[:9]:row['score_parts']={'roe':25,'owner_equity_leverage':25,'ttm_vs_annual':25,'market_cap_ratio_proxy':0}
    ff=index(financial['rows'],'code');mm=index(metrics,'code');reviews={}
    for c in codes[:9]:
        evidence={'inputs':{k:v for k,v in links['inputs'].items() if k.split(':')[0]==c},'decisions':{k:v for k,v in links['decisions'].items() if k.split(':')[0]==c},'strict_ttm':links['strict_ttm'].get(c),'metrics':mm[c],'shares':{k:entries.get(k) for k,t in tasks.items() if t['code']==c}}
        reviews[c]={'code':c,'market_date':day,'scope_sha256':scope['scope_sha256'],'observation_sha256':digest(archive['observations'][c]),'financial_row_sha256':digest(ff[c]),'input_evidence_sha256':digest(evidence),'reviewer':'synthetic fixture only','source_references':{k:'synthetic fixture only' for k in REVIEW_FIELDS},'eps_basis':'ANNUAL','fs_div':'CFS','equity_date':'20260930','sector_id':'fixture','sector_type':'GENERAL',**{k:True for k in ('common_attribution_reviewed','share_period_units_reviewed','corporate_actions_reviewed','asof_reviewed','class_asof_reviewed','provider_basis_reviewed')}}
    def reviewed_run(rev):return decide(scope,financial,kis,r,gr,v,market,links,metrics,[],archive,entries,rev,model)
    good=reviewed_run(reviews);assert good['reviewed_screen_counts']=={'A':9}
    assert all(not x['buy_signal'] and not x['investment_authorized'] for x in good['rows'])
    assert reviewed_run({})['reviewed_screen_counts']=={}
    bad=deepcopy(reviews);bad[codes[0]]['input_evidence_sha256']='0'*64
    assert reviewed_run(bad)['counts']['HOLD_REVIEW_SOURCE_CHANGED']==1
    assert reviewed_run(bad)['counts']['HOLD_INSUFFICIENT_COMPARABLE_PEERS']==8
    bad=deepcopy(reviews);bad[codes[0]]['corporate_actions_reviewed']=False
    assert reviewed_run(bad)['counts']['HOLD_REVIEW_BINDING_OR_ATTESTATION']==1
    print('INDEPENDENT_REVIEW_CONTRACT_FIXTURES_PASS 6')



if __name__=='__main__':
    a=argparse.ArgumentParser();a.add_argument('--root',type=Path,default=Path.cwd());a.add_argument('--out',type=Path,default=Path('/tmp/v5-full-pipeline'));a.add_argument('--self-test',action='store_true');a.add_argument('--persist',action='store_true');v=a.parse_args()
    if v.self_test:self_test(v.root.resolve())
    else:run(v.root,v.out,v.persist)
