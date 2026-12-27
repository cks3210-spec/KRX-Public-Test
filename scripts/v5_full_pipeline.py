"""One full-scope research pipeline. Existing data plus bounded targeted final-review evidence.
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
from v5_full_share_evidence import plan_scope, load_cache, reusable, cooldown, CACHE_REL, interim_not_reported
from v5_full_sector_valuation import reviewed_bundle, evaluate_sector, numeric_sensitivity
from v5_full_ratio_evidence import diagnose
from v5_full_decision import decide, load_reviews
from v5_full_grade_strategy import evaluate_grade
from v5_full_performance_briefing import make_snapshot, validate_snapshot, track, briefing, positive
from v5_full_annual_peer import peer_daily, existing_cohorts, direct_delta, direct_track, cohort_path
from v5_full_buy_review import evaluate as evaluate_buy_review, validate_summary as validate_buy_review, load_review_cohorts, review_delta, FINAL_COHORT, blocked_review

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


def share_coverage(scope,metrics,links,holds,entries,priority_codes=None):
    report,tasks=plan_scope(scope,metrics,links,holds,priority_codes);validate_stage(scope,report)
    counts=Counter(); complete=0
    for row in report['rows']:
        ids=row['task_ids']; n=sum(reusable(entries.get(t),tasks[t]) for t in ids)
        if ids and n==len(ids):complete+=1
        omitted=sum(interim_not_reported(entries.get(t),tasks[t]) for t in ids)
        counts.update({'planned_tasks':len(ids),'cached_tasks':n,'pending_tasks':len(ids)-n-omitted,'cached_interim_numbers_not_reported_tasks':omitted,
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


def exact_dart_archive(root,source,day,hashes):
    """Read an existing immutable financial archive, never the network."""
    if root is None:return None
    try:
        rc=source.get('receipt');period=source.get('period');year=source.get('year');corp=source.get('corp_code')
        if not (isinstance(rc,str) and re.fullmatch(r'\d{14}',rc) and rc[:8]<=day and source.get('available_not_before','99999999')<=day
                and source.get('fs_div')=='CFS' and type(year) is int and period in ('annual','q1','half','q3')):return None
        folder=(root/'data/v5_financial_m/filing_refresh/raw').resolve()
        p=(root/source['archive']).resolve()
        if not p.is_relative_to(folder) or p.name!=rc+'_CFS.json.gz' or not p.is_file() or p.stat().st_size>20*1024*1024:return None
        h=file_sha(p)
        if h!=source.get('sha256'):return None
        with gzip.open(p,'rb') as f:b=f.read(20*1024*1024+1)
        if len(b)>20*1024*1024:return None
        payload=json.loads(b);raw=payload['raw'];norm=payload['normalized'];rows=raw['list']
        rc_code={'annual':'11011','q1':'11013','half':'11012','q3':'11014'}[period]
        expected=(rc,corp,year,period)
        if (payload.get('receipt'),payload.get('corp_code'),int(payload.get('year')),payload.get('period'))!=expected:return None
        if payload.get('source')!='OpenDART fnlttSinglAcntAll' or raw.get('status')!='000' or norm.get('status')!='000':return None
        if not (norm.get('receipt')==rc and norm.get('corp_code')==corp and norm.get('fs_div')=='CFS' and int(norm.get('year'))==year
                and norm.get('report')==period and norm.get('amount_basis')==source.get('amount_basis') and norm.get('accounts')==source.get('accounts')):return None
        if not (isinstance(rows,list) and rows and all(isinstance(r,dict) and r.get('rcept_no')==rc and r.get('corp_code')==corp and str(r.get('bsns_year'))==str(year) and r.get('reprt_code')==rc_code for r in rows)):return None
        if file_sha(p)!=h:return None
        hashes[str(p.relative_to(root))]=h
        return rows
    except (OSError,ValueError,KeyError,TypeError,EOFError):return None


def direct_annual_eps(rows):
    """Only explicitly reported basic EPS, annual consolidated KRW, not diluted."""
    from decimal import Decimal as D
    if rows is None:return None,'HOLD_DART_ARCHIVE_INTEGRITY'
    hits=[r for r in rows if r.get('account_id') in ('ifrs-full_BasicEarningsLossPerShare','ifrs_BasicEarningsLossPerShare') and r.get('sj_div') in ('IS','CIS')]
    if not hits:return None,'HOLD_REPORTED_BASIC_EPS_MISSING'
    vals=[]
    for r in hits:
        a=str(r.get('thstrm_amount','')).replace(',','').strip()
        if r.get('currency')!='KRW' or not re.fullmatch(r'-?\d+(?:\.\d+)?',a):return None,'HOLD_BASIC_EPS_UNIT_OR_VALUE'
        vals.append(D(a))
    if len(set(vals))!=1:return None,'HOLD_CONFLICTING_BASIC_EPS'
    return vals[0],'DART_ANNUAL_BASIC_EPS_POSITIVE' if vals[0]>0 else 'DART_ANNUAL_BASIC_EPS_NONPOSITIVE'


def direct_owner_equity(rows):
    from decimal import Decimal as D
    if rows is None:return None
    hits=[r for r in rows if r.get('account_id') in ('ifrs-full_EquityAttributableToOwnersOfParent','ifrs_EquityAttributableToOwnersOfParent') and r.get('sj_div')=='BS']
    vals=[]
    for r in hits:
        a=str(r.get('thstrm_amount','')).replace(',','').strip()
        if r.get('currency')!='KRW' or not re.fullmatch(r'-?\d+(?:\.\d+)?',a):return None
        vals.append(D(a))
    return vals[0] if vals and len(set(vals))==1 else None


def annual_basis_review(close,cap,annual,raw,share):
    """Reconcile the *annual* EPS/BPS basis separately from interim DART BPS.
    A KRX-like displayed calculation is a hypothesis, never a provider attestation.
    The annual denominator is not replaced by today's issued count.
    """
    from decimal import Decimal as D, ROUND_HALF_UP
    out={'state':'HOLD_ANNUAL_EVIDENCE','official_krx_ratios_verified':False,'buy_signal':False}
    if not isinstance(annual,dict) or annual.get('period')!='annual' or annual.get('fs_div')!='CFS' or annual.get('amount_basis')!='ANNUAL' or type(annual.get('year')) is not int:return out
    if not isinstance(share,dict) or share.get('receipt')!=annual.get('receipt') or share.get('equity_date')!=f"{annual['year']}-12-31" or share.get('capital_structure_state')!='RECEIPT_TOTAL_EQUALS_COMMON_ONLY' or share.get('state')!='ENDING_COMMON_SHARE_CANDIDATE':
        out['state']='HOLD_ANNUAL_SHARE_PROOF';return out
    issued,treasury,end=(share.get(k) for k in ('issued','treasury','ending_common_shares'))
    if not (all(type(x) is int for x in (issued,treasury,end)) and issued>=end>0 and treasury>=0 and issued-treasury==end):
        out['state']='HOLD_ANNUAL_SHARE_ARITHMETIC';return out
    eps,_=direct_annual_eps(raw);equity=direct_owner_equity(raw);close=positive(close);cap=positive(cap)
    if None in (positive(eps),positive(equity),close,cap) or equity!=positive(annual.get('accounts',{}).get('equity')):
        out['state']='HOLD_ANNUAL_FINANCIAL_EVIDENCE';return out
    current=cap/close
    if current!=current.to_integral_value():
        out['state']='HOLD_LISTED_CAP_ARITHMETIC';return out
    e=eps.quantize(D('1'),rounding=ROUND_HALF_UP)
    b=(equity/D(end)).quantize(D('1'),rounding=ROUND_HALF_UP)
    if min(e,b)<=0:
        out['state']='HOLD_ROUNDED_DENOMINATOR';return out
    pe,pb=close/e,close/b
    out.update(state='ANNUAL_BASIS_ARITHMETIC_RESEARCH_ONLY',annual_receipt=annual['receipt'],
               accounting_basis=f"{annual['year']}_ANNUAL_CFS",eps=str(e),bps=str(b),
               per=str(pe.quantize(D('.01'),rounding=ROUND_HALF_UP)),
               pbr=str(pb.quantize(D('.01'),rounding=ROUND_HALF_UP)),
               annual_issued_common_shares=issued,listed_shares_from_cap_and_close=int(current),
               listed_share_state='ISSUED_COUNT_AGREES_CORPORATE_ACTIONS_UNREVIEWED' if current==issued else 'HOLD_CORPORATE_ACTION_REVIEW',
               ratio_source='DART_ANNUAL_DERIVED_NOT_KRX_OFFICIAL')
    return out


def select_annual_valuation(day,market,year,eps,bps,official_row=None,model=None):
    """Prefer a dated, basis-reviewed KRX display when it reconciles to
    the same annual financial evidence. No vendor request; no false review.
    Known different/unknown basis is not a comparable official source.
    A same-basis contradiction is NOT silently replaced by a calculated value.
    Thresholds and ceilings respect full-precision conservative arithmetic.
    """
    from decimal import Decimal as D, ROUND_HALF_UP
    close=positive(market.get('TDD_CLSPRC'));eps=positive(eps);bps=positive(bps)
    if None in (close,eps,bps):return {'state':'HOLD_CALCULATION_INPUT'}
    pe=close/eps;pb=close/bps
    base={'state':'CALCULATED_ANNUAL_RATIOS','ratio_source':'DART_ANNUAL_CALCULATED',
          'eps':str(eps),'bps':str(bps),'per':str(pe),'pbr':str(pb),
          'screen_per':str(pe),'screen_pbr':str(pb),
          'ceiling_eps':str(eps),'ceiling_bps':str(bps),
          'official_comparison_state':'OFFICIAL_NOT_AVAILABLE',
          'official_krx_ratios_verified':False}
    if official_row is None:return base
    if not isinstance(official_row,dict) or official_row.get('source_kind')!='KRX_OFFICIAL' or official_row.get('accounting_basis')!=f'{year}_ANNUAL_CFS':
        return {**base,'official_comparison_state':'OFFICIAL_SOURCE_OR_PERIOD_UNVERIFIED'}
    if official_row.get('code')!=market.get('ISU_CD') or official_row.get('market_date')!=day or not model:
        return {**base,'official_comparison_state':'OFFICIAL_IDENTITY_OR_DATE_UNVERIFIED'}
    try:qualified=model['qualify'](official_row,market,day)
    except (KeyError,TypeError,ValueError,AttributeError):qualified=False
    if not qualified:
        return {**base,'official_comparison_state':'OFFICIAL_REVIEW_OR_ARITHMETIC_UNVERIFIED'}
    oe,ob,op,oq=(positive(official_row.get(k)) for k in ('eps','bps','per','pbr'))
    e=eps.quantize(D('1'),rounding=ROUND_HALF_UP);b=bps.quantize(D('1'),rounding=ROUND_HALF_UP)
    if min(e,b)<=0 or None in (oe,ob,op,oq):return {'state':'HOLD_OFFICIAL_CALCULATION_INPUT'}
    if (oe,ob,op,oq)!=(e,b,(close/e).quantize(D('.01'),rounding=ROUND_HALF_UP),(close/b).quantize(D('.01'),rounding=ROUND_HALF_UP)):
        return {'state':'HOLD_OFFICIAL_SAME_BASIS_CONFLICT'}
    # Display figures are independently labeled, but rounded values may not
    # make a boundary grade or price ceiling more favorable than exact inputs.
    return {**base,'state':'OFFICIAL_ANNUAL_RATIOS_RECONCILED','ratio_source':'KRX_OFFICIAL_REVIEWED_DISPLAY',
            'eps':str(oe),'bps':str(ob),'per':str(op),'pbr':str(oq),
            'screen_per':str(max(pe,op)),'screen_pbr':str(max(pb,oq)),
            'ceiling_eps':str(min(eps,oe)),'ceiling_bps':str(min(bps,ob)),
            'official_comparison_state':'REVIEWED_DISPLAY_AND_ANNUAL_CALCULATION_AGREE',
            'official_krx_ratios_verified':False}


def annual_omitted_interim_continuity(root,scope,m,annual_share,interim_task,hashes):
    """Annual valuation research only. This is not a quarterly share-class
    or corporate-action attestation, and does not calculate interim BPS."""
    from decimal import Decimal as D
    if not root or not isinstance(annual_share,dict) or annual_share.get('state')!='ENDING_COMMON_SHARE_CANDIDATE' or annual_share.get('capital_structure_state')!='RECEIPT_TOTAL_EQUALS_COMMON_ONLY':return False
    i,t,e=(annual_share.get(k) for k in ('issued','treasury','ending_common_shares'))
    if not (all(type(x) is int for x in (i,t,e)) and i>=e>0 and t>=0 and i==t+e):return False
    from v5_full_ratio_evidence import period_end
    d=scope.get('class_archive_date');day=scope['market_date']
    if not isinstance(d,str) or not period_end(interim_task).strftime('%Y%m%d')<=d<=day:return False
    rel=f'data/v5_official_shareclass_archive/{d}.json';p=root/rel
    try:
        if not p.is_file() or hashes.get(rel)!=file_sha(p):return False
        a=json.loads(p.read_text());cl=index(a['rows'],'ISU_SRT_CD').get(m['ISU_CD'])
        if a.get('market_date')!=d or a.get('row_count')!=len(a['rows']) or not cl or cl.get('market')!=m['MARKET'] or cl.get('KIND_STKCERT_TP_NM')!='보통주' or cl.get('SECUGRP_NM')!='주권' or cl.get('market_cap_comparison_state')!='KRX_OFFICIAL_COMMON_AND_CLASS_SPECIFIC_CAP_MATCHED':return False
        close=positive(m.get('TDD_CLSPRC'));cap=positive(m.get('MKTCAP'));listed=positive(cl.get('LIST_SHRS'))
        return None not in (close,cap,listed) and listed==D(i) and close*D(i)==cap
    except (ValueError,KeyError,TypeError,OSError):return False


def dart_verified_research(root,scope,financial,grade,market,metrics,links,holds,entries,archive,source_hashes,official_rows=None,model=None):
    """A filing-based screening grade, distinct from trading authorization and
    an external reviewer attestation. No provider ratio is an official KRX ratio.
    Raw values exist only in the authenticated encrypted snapshot.
    """
    from decimal import Decimal as D, ROUND_FLOOR
    from v5_evaluation_scope import validate_scope
    from v5_full_ratio_evidence import share_result,period_end
    universe=validate_scope(scope);day=scope['market_date']
    for r in (financial,grade):validate_stage(scope,r)
    fi=index(financial['rows'],'code'); gr=index(grade['rows'],'code'); mr=index(market,'ISU_CD'); mt=index(metrics,'code')
    require(set(mr)==set(mt)==set(universe) and all(x['BAS_DD']==day for x in market),'DART_RESEARCH_SCOPE')
    # Resolve all eligible receipt-bound annual ending-share tasks for cached
    # evidence only. No change to the collector's task priorities/API budget.
    eligible_codes={c for c,row in universe.items() if row['scope_state']=='EVALUATE_COMMON_STOCK_RESEARCH_ONLY'}
    _,tasks=plan_scope(scope,metrics,links,holds,eligible_codes)
    inventory=(links.get('filing_inventory_complete') is True and links.get('filing_scanned_through')==day and not links.get('filing_refresh_error'))
    obs=archive.get('observations',{}) if archive and archive.get('state')=='KIS_BROKER_COLLECTION_COMPLETE' and archive.get('observation_session')==day else {}
    rows=[];eps_states=Counter();bps_states=Counter();counts=Counter();comparisons=Counter()
    official_by=index(official_rows or [],'code')
    valuation_sources=Counter();valuation_selection_states=Counter()
    def exact(code,rc):
        hits=[x for k,x in links['inputs'].items() if k.split(':')[0]==code and x.get('receipt')==rc and x.get('fs_div')=='CFS' and x.get('corp_code')==mt[code].get('corp_code') and links['decisions'].get(k,{}).get('receipt')==rc and not str(links['decisions'][k].get('result','')).startswith('HOLD_')]
        return hits[0] if len(hits)==1 else None
    for code,sc in sorted(universe.items()):
        r={'code':code,'market_date':day,'state':sc['scope_state'],'verified_research_grade':None,'investment_authorized':False,'buy_signal':False,'official_krx_ratios_verified':False}
        rows.append(r)
        if sc['scope_state']!='EVALUATE_COMMON_STOCK_RESEARCH_ONLY':continue
        f=fi[code];g=gr[code];a=exact(code,f.get('annual_receipt')) if f.get('annual_receipt') else None
        r['state']='HOLD_DART_ANNUAL_RECEIPT'
        years={int(day[:4])-1}
        if day[4:]<='0331':years.add(int(day[:4])-2)
        if not a or a.get('period')!='annual' or a.get('year') not in years or a.get('amount_basis')!='ANNUAL':continue
        if any(k.split(':')[0]==code and x.get('period')=='annual' and type(x.get('year')) is int and x['year']>a['year'] for k,x in links['decisions'].items()):continue
        annual_raw=exact_dart_archive(root,a,day,source_hashes)
        eps,est=direct_annual_eps(annual_raw);r['eps_state']=est;eps_states[est]+=1
        r['state']=est
        if eps is None or eps<=0:continue
        close=positive(mr[code].get('TDD_CLSPRC'));cap=positive(mr[code].get('MKTCAP'))
        if close is None or cap is None:r['state']='HOLD_OFFICIAL_CLOSE_OR_CAP';continue
        pe=close/eps
        r.update(annual_per=str(pe),annual_eps=str(eps),annual_eps_receipt=a['receipt'],per_basis=str(a['year'])+'_ANNUAL_BASIC_EPS_CFS',close_krw=str(close),class_archive_date=scope.get('class_archive_date'))
        # Derive both displayed ratio hypotheses from the SAME annual filing.
        # This diagnostic can be evaluated even if interim data is missing.
        at0,ar0=share_result(tasks,entries,code,a['receipt'],'ending')
        r['annual_basis_review']=annual_basis_review(close,cap,a,annual_raw,ar0)
        # Expose annual arithmetic readiness even when another period's proof
        # is absent, using the existing aggregate-only audit count channel.
        # This is a diagnostic count, not a second grade or official ratio.
        bps_states['ANNUAL_DIAGNOSTIC_'+r['annual_basis_review']['state']]+=1
        # The latest interim balance remains a separate evidence/risk gate only.
        # Never substitute it for the annual BPS in the annual valuation screen.
        rec=f.get('ttm_receipts',[])
        r['state']='HOLD_LATEST_INTERIM_RECEIPT'
        if f.get('financial_evidence_state')!='ANNUAL_AND_TTM_LINKED_RESEARCH_ONLY' or len(rec)!=3 or rec[0]!=a['receipt']:continue
        cur=exact(code,rec[1]);prior=exact(code,rec[2])
        if not cur or not prior or cur.get('year')!=a['year']+1 or prior.get('year')!=a['year'] or cur.get('period')!=prior.get('period') or cur.get('period') not in ('q1','half','q3') or cur.get('amount_basis')!='CUMULATIVE_INTERIM_IS_CIS':continue
        r['state']='HOLD_LATEST_INTERIM_ARCHIVE_INTEGRITY'
        cur_raw=exact_dart_archive(root,cur,day,source_hashes)
        if cur_raw is None:continue
        et,er=share_result(tasks,entries,code,cur['receipt'],'ending')
        r['state']='HOLD_COMMON_TOTAL_SHARE_PROOF'
        alternative=False
        if et and er and er.get('capital_structure_state')=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY' and er.get('equity_date')==period_end(et).isoformat():
            issued,treasury,end=(er.get(k) for k in ('issued','treasury','ending_common_shares'))
            if not (all(type(x) is int for x in (issued,treasury,end)) and issued>=end>0 and treasury>=0 and issued-treasury==end):bps_states[r['state']]+=1;continue
        elif et and er is None:
            ident=':'.join(et[k] for k in ('code','corp_code','fs_div','receipt','kind'))
            if not interim_not_reported(entries.get(ident),et):bps_states[r['state']]+=1;continue
            r['state']='HOLD_ANNUAL_KRX_CONTINUITY_WITH_INTERIM_UNREPORTED'
            if not annual_omitted_interim_continuity(root,scope,mr[code],ar0,et,source_hashes):bps_states[r['state']]+=1;continue
            alternative=True;issued=ar0['issued'];treasury=end=None
            r.update(interim_share_state='INTERIM_NUMBERS_NOT_REPORTED',interim_common_class_verified=False,corporate_actions_verified=False)
        else:bps_states[r['state']]+=1;continue
        r['state']='HOLD_KRX_LISTED_CAP_SHARE_RECONCILIATION'
        if close*D(issued)!=cap:bps_states[r['state']]+=1;continue
        equity=positive(cur['accounts'].get('equity'))
        r['state']='HOLD_POSITIVE_COMMON_EQUITY'
        if equity is None:bps_states[r['state']]+=1;continue
        if direct_owner_equity(cur_raw)!=equity:
            r['state']='HOLD_RAW_OWNER_EQUITY_MISMATCH';bps_states[r['state']]+=1;continue
        if not alternative:
            interim_bps=equity/D(end)
            r.update(interim_bps=str(interim_bps),interim_pbr_at_krx_close=str(close/interim_bps),
                     interim_bps_receipt=cur['receipt'],interim_bps_asof=er['equity_date'],
                     interim_share_basis='PERIOD_END_COMMON_ISSUED_MINUS_TREASURY')
        # Compare annual/current issued common shares and KRX capital as a
        # conservative continuity check. It is NOT a corporate-action attestation.
        at,ar=share_result(tasks,entries,code,a['receipt'],'ending')
        r['state']='HOLD_ANNUAL_CURRENT_SHARE_CONTINUITY'
        if not at or not ar or ar.get('capital_structure_state')!='RECEIPT_TOTAL_EQUALS_COMMON_ONLY' or ar.get('equity_date')!=period_end(at).isoformat():continue
        ai,atr,ae=(ar.get(k) for k in ('issued','treasury','ending_common_shares'))
        if not (all(type(x) is int for x in (ai,atr,ae)) and ai==issued and ai>=ae>0 and atr>=0 and ai-atr==ae):continue
        r['annual_share_receipt']=a['receipt'];r['share_continuity_state']='ANNUAL_COMMON_KRX_ARCHIVE_CAP_AGREE_INTERIM_UNREPORTED' if alternative else 'ANNUAL_INTERIM_CURRENT_ISSUED_COMMON_COUNTS_AGREE'
        # Annual share proof, same-filing owner equity and displayed arithmetic.
        # Keep full-precision valuation thresholds; rounded values are only used
        # to compare against a manually supplied KRX display, not to select a grade.
        annual_review=r['annual_basis_review']
        if annual_review['state']!='ANNUAL_BASIS_ARITHMETIC_RESEARCH_ONLY':
            r['state']=annual_review['state'];bps_states[r['state']]+=1;continue
        annual_equity=direct_owner_equity(annual_raw)
        bps=annual_equity/D(ae);pb=close/bps
        bps_states['DART_ANNUAL_BPS_AND_KRX_CAP_RECONCILED']+=1
        r.update(pbr=str(pb),bps=str(bps),bps_receipt=a['receipt'],bps_asof=ar['equity_date'],
                 share_basis='ANNUAL_PERIOD_END_COMMON_ISSUED_MINUS_TREASURY',
                 arithmetic_source_state='DART_SAME_ANNUAL_BASIC_EPS_COMMON_EQUITY_SHARES_KRX_CLOSE_CAP_RECONCILED',
                 pbr_basis=str(a['year'])+'_ANNUAL_OWNER_EQUITY_COMMON_SHARES_CFS')
        # KIS is optional corroboration; its accounting period is not established.
        # A numeric mismatch does not overwrite the DART annual or book value.
        q=obs.get(code,{})
        try:t=dt.datetime.fromisoformat(q['observed_at_kst']);qdate=t.utcoffset()==dt.timedelta(hours=9) and t.strftime('%Y%m%d')==day
        except (KeyError,TypeError,ValueError):qdate=False
        v=positive(q.get('eps'));w=positive(q.get('bps'))
        cmp='KIS_BASIS_UNAVAILABLE'
        if qdate and v and w:
            cmp='KIS_NUMERIC_CORROBORATION_ONLY' if abs(v/eps-1)<=D('.05') and abs(w/bps-1)<=D('.05') else 'KIS_BASIS_UNKNOWN_OR_NUMERIC_DIFFERENCE'
        r['kis_comparison_state']=cmp;comparisons[cmp]+=1
        # Daily correction/withdrawal inventory scanned through the market date;
        # NOT a requirement that every company's statements have been collected.
        # Other missing companies do not block this individually evidenced row.
        # Maintain existing strict quality, TTM, share and date checks.
        r['state']='HOLD_DISCLOSURE_INVENTORY'
        if not inventory:continue
        r['state']='HOLD_QUALITY_OR_SCORE_EVIDENCE'
        parts=g.get('score_parts')
        if f['state']!='GROWTH_AND_HEALTH_CRITERIA_MET_RESEARCH_ONLY' or not isinstance(parts,dict) or any(type(parts.get(k)) is not int or parts[k] not in (0,15,25) for k in ('roe','owner_equity_leverage','ttm_vs_annual')):continue
        selected=select_annual_valuation(day,mr[code],a['year'],eps,bps,official_by.get(code),model)
        r['valuation_selection']=selected
        valuation_selection_states[selected['state']]+=1
        if selected.get('ratio_source'):valuation_sources[selected['ratio_source']]+=1
        r['state']=selected['state']
        if selected['state'] not in ('CALCULATED_ANNUAL_RATIOS','OFFICIAL_ANNUAL_RATIOS_RECONCILED'):continue
        r['state']='BELOW_DART_VALUATION_SCREEN'
        screen_pe,screen_pb=D(selected['screen_per']),D(selected['screen_pbr'])
        val=25 if screen_pe<=12 and screen_pb<=D('1.5') else 15 if screen_pe<=20 and screen_pb<=3 else 0
        if not val:continue
        score=sum(parts[k] for k in ('roe','owner_equity_leverage','ttm_vs_annual'))+val
        r['verified_research_score']=score
        gg='A' if score>=85 else 'B' if score>=65 else None
        if gg is None:r['state']='BELOW_DART_RESEARCH_B';continue
        # Screening limit, NOT a fair price/recommendation. PER and PBR use
        # the same annual filing; interim/TTM evidence is used only for quality.
        pem,pbm=(D(12),D('1.5')) if val==25 else (D(20),D(3))
        r.update(state='DART_ANNUAL_SOURCE_RESEARCH_AB_INTERIM_UNREPORTED' if alternative else 'DART_SOURCE_VALIDATED_RESEARCH_AB',verified_research_grade=gg,
                 screening_price_ceiling_krw=str(min(pem*D(selected['ceiling_eps']),pbm*D(selected['ceiling_bps'])).to_integral_value(rounding=ROUND_FLOOR)),
                 screening_price_basis='EXISTING_R14_PER_PBR_THRESHOLDS_NOT_FAIR_PRICE')
        counts[gg]+=1
    report={'market_date':day,'scope_sha256':scope['scope_sha256'],'rows':rows,'verified_research_grade_counts':dict(counts),
            'eps_states':dict(eps_states),'bps_states':dict(bps_states),'kis_comparison_states':dict(comparisons),
            'valuation_selection_states':dict(valuation_selection_states),'valuation_source_counts':dict(valuation_sources),
            'investment_decisions_authorized':False,'final_buy_signals':0,'official_ratios_verified':False}
    report['counts']=validate_stage(scope,report)
    return report


def run_stages(scope,metrics,links,holds,market,model,archive,reviewed,review_state,entries,source_hashes=None,reviews=None,available_date=None,root=None):
    financial=evaluate(scope,metrics,links,holds)
    financial['source_sha256']=source_hashes or {}
    kis=link_kis(scope,financial,market,archive,model['sector_name'])
    priority_codes=None
    if root is not None:
        from v5_full_share_evidence import priority_research_codes
        market_by=index(market,'ISU_CD')
        priority_codes=priority_research_codes(scope,[{**m,'_priority_market_cap':market_by[m['code']]['MKTCAP']} for m in metrics],links)
    share=share_coverage(scope,metrics,links,holds,entries,priority_codes)
    ratio=diagnose(scope,financial,kis,metrics,links,holds,market,archive,entries)
    sector=evaluate_sector(scope,financial,kis,market,reviewed,review_state,model)
    sensitivity=numeric_sensitivity(scope,financial,kis,ratio,market,links,archive,reviewed,model)
    grade=evaluate_grade(scope,financial,sector,market,metrics,links)
    decision=decide(scope,financial,kis,ratio,grade,sensitivity,market,links,metrics,holds,archive,entries,reviews or {},model)
    # Only the existing authenticated reviewed-bundle path may provide
    # official comparison rows. Ordinary KIS observations never qualify.
    official=reviewed if review_state=='REVIEWED_INPUT_ASSERTIONS_ACCEPTED_RESEARCH_ONLY' else []
    direct=dart_verified_research(root,scope,financial,grade,market,metrics,links,holds,entries,archive,
                                  source_hashes if source_hashes is not None else {},official,model)
    direct_rows=index(direct['rows'],'code')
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
        row['dart_verified_research']=direct_rows[row['code']]
        # Only encrypted snapshot; never used by decision paths.
        row['krx_close_ratio_research']=normalized_rows[row['code']]
        v=sens[row['code']]
        row['valuation_sensitivity']={k:v[k] for k in ('state','peer_count','hypothesis','conditional_range_krw') if k in v}
    snapshot['upstream_sha256']['valuation_sensitivity']=digest(sensitivity)
    snapshot['upstream_sha256']['krx_close_ratio_research']=digest(normalized)
    snapshot['upstream_sha256']['reviewed_screen']=digest(decision)
    snapshot['upstream_sha256']['dart_verified_research']=digest(direct)
    snapshot['snapshot_sha256']=digest({k:v for k,v in snapshot.items() if k!='snapshot_sha256'})
    validate_snapshot(snapshot)
    return snapshot,share,{'financial':financial['counts'],'annual_link_diagnostics':financial['annual_link_diagnostic_counts'],'annual_link_diagnostic_rows':financial['annual_link_diagnostic_rows'],'kis':kis['counts'],'krx_close_ratio_research':normalized['counts'],'krx_close_mismatch_research_hypotheses':normalized['mismatched_price_hypotheses'],'sector':sector['counts'],'grade':grade['counts'],'ratio_evidence':ratio['counts'],'ratio_numeric_matches':ratio['numeric_match_counts'],'valuation_sensitivity':sensitivity['counts'],'reviewed_screen':decision['counts'],'reviewed_screen_grade_counts':decision['reviewed_screen_counts'],
        'dart_verified_research_grade_counts':direct['verified_research_grade_counts'],'dart_verified_research_states':direct['counts'],
        'dart_reported_eps_states':direct['eps_states'],'dart_bps_states':direct['bps_states'],'dart_kis_comparison_states':direct['kis_comparison_states'],
        'dart_valuation_selection_states':direct['valuation_selection_states'],'dart_valuation_source_counts':direct['valuation_source_counts']}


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
    snapshot,share,counts=run_stages(scope,metrics,links,holds,market,model,archive,reviewed,state,entries,hashes_,reviews,available_date,root)
    # Separate conditional annual peer price, never an input to legacy grades or buys.
    peer=peer_daily(root,scope,market,snapshot,links,model,key,hashes_)
    for row in snapshot['rows']:
        if row['code'] in peer['rows']:row['annual_peer_price_research']=peer['rows'][row['code']]
    risk_archive=None
    status=root/'data/v5_kis_valuation/sessions'/day/'status.json'
    if archive is not None and p.is_file() and status.is_file():
        h=file_sha(p);sh=file_sha(status);b=json.loads(status.read_text())
        if b.get('observation_session')==day and b.get('encrypted_observation_sha256')==h and b.get('state') in ('KIS_BROKER_COLLECTION_COMPLETE','KIS_BROKER_PARTIAL_CHECKPOINT'):
            hashes_[str(p.relative_to(root))]=h;hashes_[str(status.relative_to(root))]=sh;risk_archive=archive
    try:
        review,review_rows=evaluate_buy_review(root,scope,market,snapshot,links,peer,model,risk_archive,key,hashes_,exact_dart_archive,persist,os.environ.get('DART_API_KEY',''))
        validate_buy_review(review,day,counts['dart_verified_research_grade_counts'])
    except Exception:
        # A new review-path fault must not stop the existing research evaluation.
        # No approvals or invented API-call counts on an unverified path.
        review,review_rows=blocked_review(snapshot,day)
        validate_buy_review(review,day,counts['dart_verified_research_grade_counts'])
    for row in snapshot['rows']:
        if row['code'] in review_rows:row['final_buy_review']=review_rows[row['code']]
    snapshot['upstream_sha256']['final_buy_review']=digest(review_rows)
    snapshot['upstream_sha256']['annual_peer_price']=digest(peer)
    snapshot['snapshot_sha256']=digest({k:v for k,v in snapshot.items() if k!='snapshot_sha256'})
    validate_snapshot(snapshot)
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
    # Direct annual grades use an append-only independent cohort, even with no KIS archive.
    cohort_hashes={};cohorts=existing_cohorts(root,key,read_snapshot,cohort_hashes)
    require(all(c['market_date']<=day for c in cohorts),'FUTURE_DIRECT_COHORT')
    strict_inventory=inventory and links.get('filing_scanned_through')==day and not links.get('filing_refresh_error')
    delta=direct_delta(snapshot,cohorts,strict_inventory,peer)
    if delta:cohorts.append(delta)
    review_hashes={};review_cohorts=load_review_cohorts(root,key,read_snapshot,review_hashes)
    require(all(x['market_date']<=day for x in review_cohorts),'FUTURE_FINAL_REVIEW_COHORT')
    final_delta=review_delta(snapshot,review_cohorts,review_rows)
    if final_delta:review_cohorts.append(final_delta)
    sessions,prices,hist=history(root,day,market,previous+cohorts+review_cohorts)
    performance=track(previous,sessions,prices,day)
    direct_perf=direct_track(cohorts,sessions,prices,day)
    final_perf=direct_track(review_cohorts,sessions,prices,day)
    counts['annual_peer_daily_price_states']=peer['price_states']
    counts['annual_peer_daily_reference_states']={peer['state']:1}
    counts['annual_peer_daily_filter_counts']=peer.get('peer_filter_counts',{})
    counts['dart_direct_cohort_grade_counts']=direct_perf['grade_counts']
    counts['dart_direct_cohort_performance_counts']=direct_perf['horizon_counts']
    report=briefing(scope,snapshot,performance)
    report.update(state='FULL_SCOPE_RESEARCH_ONLY',same_date_complete_kis=complete,share_evidence=share,stage_counts=counts,
                  snapshot_state=persist_state,history=hist,financial_api_calls=0,review_state=review_status,
                  reviewed_screen_grade_counts=counts['reviewed_screen_grade_counts'],
                  reviewed_screen_count=sum(counts['reviewed_screen_grade_counts'].values()),
                  blockers=['KIS accounting basis, common-share amounts and corporate actions remain independently unreviewed',
                            'External reviewed screen remains separate; DART source-validated research grades are in stage_counts and never grant trade authorization'],
                  source_sha256=hashes_)
    eligible={r['code'] for r in scope['rows'] if r['scope_state']=='EVALUATE_COMMON_STOCK_RESEARCH_ONLY'}
    counts['latest_interim_growth_research']=dict(Counter(r.get('latest_interim_growth_state') or 'HOLD_INTERIM_METRICS_NOT_AVAILABLE' for r in metrics if r['code'] in eligible))
    report['kis_scope_reconciliation']=kis_reconciliation
    report['dart_direct_research_performance']=direct_perf
    report['annual_peer_reference_summary']={k:v for k,v in peer.items() if k!='rows'}
    report['final_buy_review']=review
    report['final_buy_review_performance_counts']=final_perf['horizon_counts']
    report['financial_api_calls']=review['targeted_event_api_calls']
    if kis_reconciliation['state']=='HOLD_STALE_SCOPE_UNRECONCILED':report['blockers'].append('KIS delayed-scope capture not reconciled; no complete coverage claim')
    report['filing_inventory_complete']=inventory
    report['filing_scanned_through']=links.get('filing_scanned_through')
    if not inventory:report['blockers'].append('Filing inventory incomplete or unknown; saved-receipt research only; no new selection snapshot')
    require(all(file_sha(root/rel)==h for rel,h in {**hashes_,**hist['source_sha256'],**cohort_hashes,**review_hashes}.items()),'SOURCE_CHANGED')
    if persist and delta:write_snapshot(cohort_path(root,delta),delta,key)
    if persist and final_delta:write_snapshot(root/FINAL_COHORT/final_delta['snapshot_sha256']/(day+'.aes'),final_delta,key)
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


def dart_research_self_test():
    from copy import deepcopy
    from v5_evaluation_scope import build_scope
    code='000001';corp='12345678';day='20261126';year=2025;rc='20260319000001';cur_rc='20261113000001';prior_rc='20251113000001'
    market=[{'ISU_CD':code,'BAS_DD':day,'MARKET':'KOSPI','MKTCAP':'100000000000','TDD_CLSPRC':'1000'}]
    cl={'market_date':day,'row_count':1,'rows':[{'ISU_SRT_CD':code,'market':'KOSPI','KIND_STKCERT_TP_NM':'보통주','SECUGRP_NM':'주권'}]}
    scope=build_scope(day,market,cl)
    def stage(row):return {'market_date':day,'scope_sha256':scope['scope_sha256'],'rows':[{'code':code,'market_date':day,**row}],'investment_decisions_authorized':False,'final_buy_signals':0}
    fr=stage({'state':'GROWTH_AND_HEALTH_CRITERIA_MET_RESEARCH_ONLY','financial_evidence_state':'ANNUAL_AND_TTM_LINKED_RESEARCH_ONLY','annual_receipt':rc,'ttm_receipts':[rc,cur_rc,prior_rc]})
    g=stage({'state':'HOLD_NO_VERIFIED_FAIR_PRICE','score_parts':{'roe':25,'owner_equity_leverage':25,'ttm_vs_annual':25,'market_cap_ratio_proxy':0},'research_grade':'A'})
    metrics=[{'code':code,'market_date':day,'year':str(year),'annual_receipt':rc,'corp_code':corp,'fs_div':'CFS'}]
    with TemporaryDirectory() as d:
        root=Path(d);folder=root/'data/v5_financial_m/filing_refresh/raw';folder.mkdir(parents=True)
        def source(receipt,yr,period,profit,equity,eps=None):
            ac={'profit':profit,'equity':equity};basis='ANNUAL' if period=='annual' else 'CUMULATIVE_INTERIM_IS_CIS'
            record={'rcept_no':receipt,'corp_code':corp,'bsns_year':str(yr),'reprt_code':'11011' if period=='annual' else '11014','sj_div':'BS','currency':'KRW','account_id':'ifrs-full_EquityAttributableToOwnersOfParent','thstrm_amount':str(equity)}
            records=[record]
            if eps is not None:records.append({**record,'sj_div':'CIS','account_id':'ifrs-full_BasicEarningsLossPerShare','thstrm_amount':str(eps)})
            payload={'source':'OpenDART fnlttSinglAcntAll','receipt':receipt,'corp_code':corp,'year':yr,'period':period,
                     'raw':{'status':'000','list':records},'normalized':{'status':'000','receipt':receipt,'corp_code':corp,'fs_div':'CFS','year':yr,'report':period,'amount_basis':basis,'accounts':ac}}
            fpath=folder/(receipt+'_CFS.json.gz');fpath.write_bytes(gzip.compress(json.dumps(payload).encode()))
            return {'receipt':receipt,'year':yr,'period':period,'corp_code':corp,'fs_div':'CFS','amount_basis':basis,'accounts':ac,'available_not_before':receipt[:8],'archive':str(fpath.relative_to(root)),'sha256':file_sha(fpath)}
        aa=source(rc,2025,'annual',10_000_000_000,95_000_000_000,100)
        cc=source(cur_rc,2026,'q3',9_000_000_000,100_000_000_000)
        pp=source(prior_rc,2025,'q3',7_000_000_000,90_000_000_000)
        inputs={f"{code}:{v['year']}:{v['period']}":v for v in (aa,cc,pp)}
        links={'inputs':inputs,'decisions':{k:{**{p:v[p] for p in ('receipt','corp_code','year','period')},'result':'LINK_CUMULATIVE_ONLY' if v['period']!='annual' else 'APPLY_NEW'} for k,v in inputs.items()},'strict_ttm':{code:{'receipts':[rc,cur_rc,prior_rc],'fs_div':'CFS','ttm_profit':12_000_000_000}},
               'filing_inventory_complete':True,'filing_scanned_through':day,'filing_refresh_error':False}
        _,tasks=plan_scope(scope,metrics,links,[],{code})
        tid,t=next((k,t) for k,t in tasks.items() if t['kind']=='ending' and t['period']=='q3')
        aid,at=next((k,t) for k,t in tasks.items() if t['kind']=='ending' and t['period']=='annual')
        entries={tid:{'task':t,'result':{'state':'ENDING_COMMON_SHARE_CANDIDATE','receipt':cur_rc,'issued':100_000_000,'treasury':0,'ending_common_shares':100_000_000,'equity_date':'2026-09-30','source':'stockTotqySttus','capital_structure_state':'RECEIPT_TOTAL_EQUALS_COMMON_ONLY'}}}
        entries[aid]={'task':at,'result':{**entries[tid]['result'],'receipt':rc,'equity_date':'2025-12-31'}}
        def run(m=market,gg=g,ll=links,ee=entries,arc=None,ff=fr):
            return dart_verified_research(root,scope,ff,gg,m,metrics,ll,[],ee,arc,{})
        res=run();r=res['rows'][0]
        assert res['verified_research_grade_counts']=={'A':1} and r['verified_research_grade']=='A'
        from decimal import Decimal as D
        assert r['annual_per']=='10' and r['bps']=='950' and D(r['pbr'])==D(1000)/D(950) and r['screening_price_ceiling_krw']=='1200'
        assert r['annual_eps_receipt']==r['bps_receipt']==rc and r['bps_asof']=='2025-12-31'
        assert r['interim_bps']=='1000' and r['interim_bps_receipt']==cur_rc
        annual_review=r['annual_basis_review']
        assert annual_review['per']=='10.00' and annual_review['pbr']=='1.05' and annual_review['bps']=='950'
        assert annual_review['official_krx_ratios_verified'] is False
        # A grade must use annual BPS rather than interim BPS near a threshold.
        # With price 1,450, annual PBR exceeds 1.5 whereas interim PBR is 1.45.
        # Annual PER 14.5 already triggers 15 points, so make reported annual
        # EPS 150 in an isolated new fixture before checking the PBR boundary.
        aa2=source(rc,2025,'annual',10_000_000_000,95_000_000_000,150)
        ll2=deepcopy(links);ll2['inputs'][f'{code}:2025:annual']=aa2
        m2=[{**market[0],'TDD_CLSPRC':'1450','MKTCAP':'145000000000'}]
        z=run(m=m2,ll=ll2)['rows'][0]
        assert z['verified_research_score']==90 and D(z['pbr'])>D('1.5') and D(z['interim_pbr_at_krx_close'])<D('1.5')
        # Restore fixture bytes and same receipt metadata for the original tests.
        aa_restored=source(rc,2025,'annual',10_000_000_000,95_000_000_000,100)
        links['inputs'][f'{code}:2025:annual']=aa_restored
        aa=aa_restored
        # Annual display comparison can pass independently of interim proof;
        # the original grade gate must still fail closed.
        ep=deepcopy(entries);ep.pop(tid)
        zz=run(ee=ep)['rows'][0]
        assert zz['annual_basis_review']['state']=='ANNUAL_BASIS_ARITHMETIC_RESEARCH_ONLY'
        assert zz['state']=='HOLD_COMMON_TOTAL_SHARE_PROOF' and zz['verified_research_grade'] is None
        assert not (r['official_krx_ratios_verified'] or r['investment_authorized'] or r['buy_signal'])
        assert r['valuation_selection']['ratio_source']=='DART_ANNUAL_CALCULATED'
        candidate={'code':code,'market_date':day,'market':'KOSPI','source_kind':'KRX_OFFICIAL',
                   'accounting_basis':'2025_ANNUAL_CFS','eps':'100','bps':'950','per':'10.00','pbr':'1.05'}
        # Synthetic qualifier only; real pipeline uses the existing Stage7
        # evidence/date/class/close/positive-value qualifier and reviewed bundle.
        model_fixture={'qualify':lambda row,m,d:row.get('approved') is True}
        def pick(row=None,m=market[0],e=D(100),b=D(950)):
            return select_annual_valuation(day,m,year,e,b,row,model_fixture)
        assert pick()['ratio_source']=='DART_ANNUAL_CALCULATED'
        assert pick(candidate)['official_comparison_state']=='OFFICIAL_REVIEW_OR_ARITHMETIC_UNVERIFIED'
        official={**candidate,'approved':True}
        assert pick(official)['ratio_source']=='KRX_OFFICIAL_REVIEWED_DISPLAY'
        assert pick({**official,'accounting_basis':'TTM'})['ratio_source']=='DART_ANNUAL_CALCULATED'
        assert pick({**official,'market_date':'20261125'})['ratio_source']=='DART_ANNUAL_CALCULATED'
        assert pick({**official,'source_kind':'KIS_BROKER'})['ratio_source']=='DART_ANNUAL_CALCULATED'
        assert pick({**official,'bps':'951'})['state']=='HOLD_OFFICIAL_SAME_BASIS_CONFLICT'
        assert pick({**official,'pbr':'1.06'})['state']=='HOLD_OFFICIAL_SAME_BASIS_CONFLICT'
        # The actual scoring path consumes selected official ratios but never
        # grants final trade authority; conflicts block that individual stock.
        x=dart_verified_research(root,scope,fr,g,market,metrics,links,[],entries,None,{},[official],model_fixture)
        assert x['verified_research_grade_counts']=={'A':1}
        assert x['rows'][0]['valuation_selection']['ratio_source']=='KRX_OFFICIAL_REVIEWED_DISPLAY'
        assert x['valuation_source_counts']=={'KRX_OFFICIAL_REVIEWED_DISPLAY':1}
        assert not x['final_buy_signals'] and not x['investment_decisions_authorized']
        x=dart_verified_research(root,scope,fr,g,market,metrics,links,[],entries,None,{},[{**official,'bps':'951'}],model_fixture)
        assert x['counts']['HOLD_OFFICIAL_SAME_BASIS_CONFLICT']==1 and not x['verified_research_grade_counts']
        print('OFFICIAL_FIRST_CALCULATED_FALLBACK_SELF_TEST_PASS')
        gb=deepcopy(g);gb['rows'][0]['score_parts']={'roe':15,'owner_equity_leverage':15,'ttm_vs_annual':15,'market_cap_ratio_proxy':25}
        assert run(gg=gb)['verified_research_grade_counts']=={'B':1}
        gb['rows'][0]['research_grade']=None
        gb['rows'][0]['score_parts']['market_cap_ratio_proxy']=0
        assert run(gg=gb)['verified_research_grade_counts']=={'B':1}
        assert direct_owner_equity(exact_dart_archive(root,cc,day,{}))==100_000_000_000
        assert direct_owner_equity([{'sj_div':'BS','account_id':'ifrs-full_Equity','currency':'KRW','thstrm_amount':'100'}]) is None
        ee=deepcopy(entries);ee[tid]['result'].pop('capital_structure_state')
        assert run(ee=ee)['counts']['HOLD_COMMON_TOTAL_SHARE_PROOF']==1
        mm=[{**market[0],'MKTCAP':'100000001000'}];assert run(m=mm)['counts']['HOLD_KRX_LISTED_CAP_SHARE_RECONCILIATION']==1
        ee=deepcopy(entries);ee.pop(aid)
        assert run(ee=ee)['counts']['HOLD_ANNUAL_CURRENT_SHARE_CONTINUITY']==1
        ee=deepcopy(entries);ee[aid]['result'].update(issued=50_000_000,ending_common_shares=50_000_000)
        assert run(ee=ee)['counts']['HOLD_ANNUAL_CURRENT_SHARE_CONTINUITY']==1
        ll=deepcopy(links);ll['filing_inventory_complete']=False
        assert run(ll=ll)['counts']['HOLD_DISCLOSURE_INVENTORY']==1 and not run(ll=ll)['verified_research_grade_counts']
        ll=deepcopy(links);ll['decisions'][f'{code}:2025:annual']['result']='HOLD_ANNUAL_WITHDRAWAL_REVIEW'
        assert not run(ll=ll)['verified_research_grade_counts']
        old=deepcopy(fr);old['rows'][0]['state']='REVIEW_GROWTH_OR_HEALTH_RISK'
        assert not run(ff=old)['verified_research_grade_counts']
        bad=deepcopy(aa);bad['sha256']='0'*64
        assert exact_dart_archive(root,bad,day,{}) is None
        raw=exact_dart_archive(root,aa,day,{})
        assert raw and direct_annual_eps(raw)[0]==100
        assert direct_annual_eps(raw+[{**raw[-1],'thstrm_amount':'101'}])[0] is None
        # One fully evidenced eligible stock and one entirely missing eligible
        # stock: the latter must not postpone the former's screening grade.
        other='000002'
        m_partial=market+[{**market[0],'ISU_CD':other}]
        c_partial={**cl,'row_count':2,'rows':cl['rows']+[{**cl['rows'][0],'ISU_SRT_CD':other}]}
        s_partial=build_scope(day,m_partial,c_partial)
        def expand(report,missing):
            return {**report,'scope_sha256':s_partial['scope_sha256'],
                    'rows':report['rows']+[{'code':other,'market_date':day,**missing}]}
        f_partial=expand(fr,{'state':'HOLD_ANNUAL_RECEIPT_EVIDENCE','annual_receipt':None,'financial_evidence_state':'HOLD_ANNUAL_RECEIPT_EVIDENCE'})
        g_partial=expand(g,{'state':'HOLD_SCORE_RECEIPT_EVIDENCE','score_parts':None})
        met_partial=metrics+[{'code':other,'market_date':day,'year':str(year),'annual_receipt':'','corp_code':'87654321','fs_div':'CFS'}]
        def partial(ll):
            return dart_verified_research(root,s_partial,f_partial,g_partial,m_partial,met_partial,ll,[],entries,None,{})
        z=partial(links)
        zz=index(z['rows'],'code')
        assert z['verified_research_grade_counts']=={'A':1} and zz[code]['verified_research_grade']=='A'
        assert zz[other]['state']=='HOLD_DART_ANNUAL_RECEIPT' and zz[other]['verified_research_grade'] is None
        assert z['bps_states']['ANNUAL_DIAGNOSTIC_ANNUAL_BASIS_ARITHMETIC_RESEARCH_ONLY']==1
        assert not z['investment_decisions_authorized'] and z['final_buy_signals']==0
        bad=deepcopy(links);bad['filing_inventory_complete']=False
        assert partial(bad)['verified_research_grade_counts']=={}
        bad=deepcopy(links);bad['decisions'][f'{code}:2025:annual']['result']='HOLD_ANNUAL_WITHDRAWAL_REVIEW'
        assert partial(bad)['verified_research_grade_counts']=={}
        print('DART_PARTIAL_COMPANY_COVERAGE_SELF_TEST_PASS')
        print('DART_SOURCE_VALIDATED_RESEARCH_AB_ANNUAL_BASIS_SELF_TEST_PASS')



def self_test(root):
    dart_research_self_test()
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
