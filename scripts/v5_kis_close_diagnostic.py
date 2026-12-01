"""Aggregate-only diagnosis of existing KIS observations. No network, no writes to repository data.
Does not modify any comparison, valuation, or investment authorization gate.
"""
import argparse
import datetime as dt
import json
import os
from collections import Counter, defaultdict
from pathlib import Path
from decimal import Decimal, InvalidOperation
from v5_evaluation_scope import require, validate_scope, index, file_sha
from v5_full_financial_evaluation import load_sources, csv_rows
from v5_full_kis_evaluation import reader

ELIGIBLE = 'EVALUATE_COMMON_STOCK_RESEARCH_ONLY'
KST = dt.timezone(dt.timedelta(hours=9))


def positive(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def observation_time(row, day):
    try:
        t = dt.datetime.fromisoformat(row['observed_at_kst'])
        if t.tzinfo is not None and t.utcoffset() == dt.timedelta(hours=9) and t.strftime('%Y%m%d') == day:
            return t
    except (KeyError, ValueError, TypeError):
        pass
    return None


def bucket(t):
    return f'{t.hour:02d}:{t.minute//15*15:02d}'


def diagnose(scope, market_rows, same, previous_rows, next_archive, next_day):
    universe = validate_scope(scope)
    day = scope['market_date']
    market = index(market_rows, 'ISU_CD')
    require(set(market) == set(universe) and all(r['BAS_DD'] == day for r in market.values()), 'MARKET_SCOPE_MISMATCH')
    require(same['observation_session'] == day and same['state'] == 'KIS_BROKER_COLLECTION_COMPLETE','SAME_DAY_KIS_NOT_COMPLETE')
    if next_archive is not None:
        require(next_archive['observation_session'] == next_day and next_archive['universe_reference_date'] == day and next_archive['state'] == 'KIS_BROKER_COLLECTION_COMPLETE','NEXT_ARCHIVE_NOT_BOUND_TO_REFERENCE_DAY')
    prev = index(previous_rows, 'ISU_CD')
    obs = same['observations']; nxt = next_archive['observations'] if next_archive else {}
    counts = Counter(); mismatch_prev = Counter(); mismatch_next = Counter(); timings = defaultdict(Counter); direction = Counter(); ratio_math = Counter(); prev_consistency = Counter()
    for code, sc in universe.items():
        if sc['scope_state'] != ELIGIBLE:
            continue
        counts['eligible'] += 1
        if not sc['numeric_provider_code']:
            counts['identifier_unsupported'] += 1; continue
        if code not in obs:
            counts['observation_missing'] += 1; continue
        q = obs[code]; t = observation_time(q,day)
        if t is None:
            counts['observation_date_invalid'] += 1; continue
        price = positive(q.get('observed_price')); close = positive(market[code].get('TDD_CLSPRC'))
        if price is None or close is None:
            counts['close_mismatch'] += 1; counts['nonpositive_or_missing_price_subset'] += 1; continue
        if price == close:
            counts['close_match'] += 1; timings[bucket(t)]['match'] += 1; continue
        counts['close_mismatch'] += 1; timings[bucket(t)]['mismatch'] += 1
        direction['above_krx' if price > close else 'below_krx'] += 1
        old = positive(prev.get(code,{}).get('TDD_CLSPRC'))
        implied = positive(q.get('implied_previous_close'))
        mismatch_prev['unavailable' if old is None else 'observed_equals_previous_krx' if price == old else 'observed_differs_previous_krx'] += 1
        prev_consistency['unavailable' if old is None or implied is None else 'implied_previous_matches' if implied == old else 'implied_previous_differs'] += 1
        n = nxt.get(code,{})
        next_prior = positive(n.get('implied_previous_close')) if observation_time(n,next_day) else None
        mismatch_next['unavailable' if next_prior is None else 'next_implied_previous_equals_krx' if next_prior == close else 'next_implied_previous_equals_observed' if next_prior == price else 'next_implied_previous_differs_both'] += 1
        per,pbr,eps,bps = [positive(q.get(k)) for k in ('per','pbr','eps','bps')]
        if None in (per,pbr,eps,bps): ratio_math['missing_or_nonpositive']+=1
        else:
            def agrees(v): return abs(per*eps/v-1)<=Decimal('.05') and abs(pbr*bps/v-1)<=Decimal('.05')
            a,b=agrees(price),agrees(close)
            ratio_math['both' if a and b else 'observed_only' if a else 'krx_only' if b else 'neither']+=1
    require(sum(counts[k] for k in ('identifier_unsupported','observation_missing','observation_date_invalid','close_mismatch','close_match'))==counts['eligible'],'DIAGNOSTIC_SCOPE_INCOMPLETE')
    # No security identifiers, raw prices, financial figures, exact timestamps, or decrypted data are emitted.
    return {'state':'AGGREGATE_KIS_CLOSE_DIAGNOSTIC_ONLY','market_date':day,'next_observation_session':next_day if next_archive else None,'market_rows':len(market),'scope_sha256':scope['scope_sha256'],'counts':dict(counts),'mismatch_direction':dict(direction),'mismatch_previous_krx':dict(mismatch_prev),'same_observation_implied_previous':dict(prev_consistency),'mismatch_next_session_implied_previous':dict(mismatch_next),'mismatch_ratio_arithmetic':dict(ratio_math),'observation_15min_buckets':{k:dict(v) for k,v in sorted(timings.items())},'financial_api_calls':0,'investment_decisions_authorized':False,'final_buy_signals':0,'venue_or_effective_time_verified':False,'notes':['Patterns are diagnostic clues, not proof of market venue, price timestamp or ratio accounting basis.','No price matching gate has been relaxed. Next-session comparison is available only for a complete reference-bound archive.']}


def run(root):
    import exchange_calendars as xc
    root = root.resolve(); scope,_,_,_,hashes=load_sources(root); day=scope['market_date']; market=csv_rows(root/'data/latest.csv')
    date=dt.datetime.strptime(day,'%Y%m%d').date(); cal=xc.get_calendar('XKRX',start=str(date-dt.timedelta(days=30)),end=str(date+dt.timedelta(days=30)))
    require(cal.is_session(str(date)),'DIAGNOSTIC_NON_SESSION')
    prev_day=cal.previous_session(str(date)).strftime('%Y%m%d'); next_day=cal.next_session(str(date)).strftime('%Y%m%d')
    prev_path=root/'data/v5_official_market_archive'/f'{prev_day}.csv'
    prev=csv_rows(prev_path) if prev_path.is_file() else []
    require(all(r['BAS_DD']==prev_day for r in prev),'PREVIOUS_MARKET_DATE_MISMATCH')
    key=os.environ.get('KIS_DATA_ARCHIVE_KEY',''); ns=reader(root); base=root/'data/v5_kis_valuation/sessions'
    a=base/day/'observations.aes'; b=base/next_day/'observations.aes'
    require(a.is_file(),'MISSING_SAME_DAY_KIS_ARCHIVE')
    same=ns['load_broker'](a,day,key); later=ns['load_broker'](b,next_day,key) if b.is_file() else None
    if later is not None and (later['state']!='KIS_BROKER_COLLECTION_COMPLETE' or later.get('universe_reference_date')!=day): later=None
    out=diagnose(scope,market,same,prev,later,next_day)
    require(all(file_sha(root/rel)==h for rel,h in hashes.items()),'SOURCE_CHANGED')
    return out


def self_test():
    from v5_evaluation_scope import build_scope
    day='20261130'; next_day='20261201'; codes=['000001','000002','000003','000004','000005','00A006','000007']
    market=[{'ISU_CD':c,'BAS_DD':day,'MKTCAP':'100000000000','MARKET':'KOSPI','TDD_CLSPRC':'100'} for c in codes]
    cl={'market_date':day,'row_count':len(codes),'rows':[{'ISU_SRT_CD':c,'market':'KOSPI','KIND_STKCERT_TP_NM':'보통주','SECUGRP_NM':'주권'} for c in codes]}
    scope=build_scope(day,market,cl)
    def q(price,time='2026-11-30T16:50:00+09:00',prior='90'):
        return {'observed_price':price,'implied_previous_close':prior,'observed_at_kst':time,'per':'10','pbr':'1','eps':'10','bps':'100'}
    obs={'000001':q('100'),'000002':q('90'),'000003':q('110'),'000004':q('0'),'000005':q('100','2026-12-01T16:50:00+09:00')}
    same={'observation_session':day,'state':'KIS_BROKER_COLLECTION_COMPLETE','observations':obs}
    prev=[{'ISU_CD':c,'TDD_CLSPRC':'90'} for c in codes]
    n={'observation_session':next_day,'universe_reference_date':day,'state':'KIS_BROKER_COLLECTION_COMPLETE','observations':{'000002':q('120','2026-12-01T16:50:00+09:00','100'),'000003':q('120','2026-12-01T16:50:00+09:00','110')}}
    r=diagnose(scope,market,same,prev,n,next_day)
    assert r['counts']=={'eligible':7,'close_match':1,'close_mismatch':3,'nonpositive_or_missing_price_subset':1,'observation_date_invalid':1,'identifier_unsupported':1,'observation_missing':1}
    assert r['mismatch_previous_krx']=={'observed_equals_previous_krx':1,'observed_differs_previous_krx':1}
    assert r['mismatch_next_session_implied_previous']=={'next_implied_previous_equals_krx':1,'next_implied_previous_equals_observed':1}
    assert diagnose(scope,market,same,prev,None,next_day)['mismatch_next_session_implied_previous']=={'unavailable':2}
    assert r['financial_api_calls']==0 and r['final_buy_signals']==0 and r['venue_or_effective_time_verified'] is False
    assert not any(c in json.dumps(r) for c in codes)
    for a,b in [({**same,'observation_session':next_day},n),(same,{**n,'universe_reference_date':next_day})]:
        try: diagnose(scope,market,a,prev,b,next_day)
        except ValueError: pass
        else: raise AssertionError('INVALID_ARCHIVE_ACCEPTED')
    print('KIS_CLOSE_DIAGNOSTIC_SELF_TEST_PASS 8')


def main():
    p=argparse.ArgumentParser();p.add_argument('--self-test',action='store_true');p.add_argument('--root',type=Path,default=Path.cwd());p.add_argument('--out',type=Path);a=p.parse_args()
    if a.self_test:self_test();return
    require(a.out is not None,'OUTPUT_REQUIRED'); result=run(a.root)
    a.out.parent.mkdir(parents=True,exist_ok=True); a.out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n');print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
