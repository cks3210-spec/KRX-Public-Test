"""Full-scope receipt-bound share evidence collector. Never certifies valuation or emits raw values publicly."""
import argparse, csv, datetime as dt, hashlib, io, json, os, re, sys, time, zipfile
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen, HTTPRedirectHandler, build_opener
from defusedxml import ElementTree as ET
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes
ROOT=Path.cwd().resolve()
BASE='https://opendart.fss.or.kr/api/'
REPORTS={'annual':'11011','q1':'11013','half':'11012','q3':'11014'}
MAX_CALLS=1000
PARSER_VERSION=6
ENDING_PROOF_VERSION=2
LIMIT=40*1024*1024
AAD=b'KRX-V5-DART-SHARE-EVIDENCE-FULL-V1'

def require(ok,reason):
    if not ok: raise ValueError(reason)
def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
def read(p): return json.loads(p.read_text(encoding='utf-8-sig'))
def checked(path,digest):
    p=(ROOT/path).resolve(); require(p.is_relative_to(ROOT) and p.is_file() and sha(p)==digest,'SOURCE_HASH_MISMATCH');return p
def receipt(s,day): return isinstance(s,str) and re.fullmatch(r'\d{14}',s) and s[:8]<=day

def number(v):
    s=str(v).strip().replace(',','')
    return int(s) if re.fullmatch(r'[0-9]{1,18}',s) else None

INTERIM_OMITTED='HOLD_INTERIM_SHARE_NUMBERS_NOT_REPORTED'

def omitted_interim(rows,corp,rc,year,period):
    # An immutable receipt with blank total and note is an availability marker,
    # never common-share evidence and never zero shares.
    if period not in ('q1','half','q3') or len(rows)!=2:return None
    day=year+'-'+{'q1':'03-31','half':'06-30','q3':'09-30'}[period]
    if any(x.get('corp_code')!=corp or x.get('rcept_no')!=rc or x.get('stlm_dt')!=day for x in rows):return None
    by={re.sub(r'\s+','',str(x.get('se',''))):x for x in rows}
    if set(by)!={'합계','비고'}:return None
    blank=lambda v:v is None or (isinstance(v,str) and v.strip() in ('','-','–','—'))
    if not all(blank(by['합계'].get(k)) for k in ('istc_totqy','tesstk_co','distb_stock_co')):return None
    meta={'rcept_no','corp_code','corp_cls','corp_name','stlm_dt','se'}
    benign={'','-','–','—','0','해당사항없음','해당없음','해당사항없습니다','변동없음','없음','해당사항없음.'}
    if any(v is not None and re.sub(r'\s+','',str(v)) not in benign for k,v in by['비고'].items() if k not in meta):return None
    # Other numeric/text total fields, if present, may be material; reject
    # rather than interpret them as no capital changes.
    if any(not blank(v) and str(v).strip() not in ('0','0.0') for k,v in by['합계'].items() if k not in meta and k!='isu_stock_totqy'):return None
    return {'state':INTERIM_OMITTED,'receipt':rc,'equity_date':day,'source':'stockTotqySttus','ending_proof_version':ENDING_PROOF_VERSION,'not_common_share_proof':True}

def interim_not_reported(entry,task):
    if not isinstance(entry,dict) or entry.get('task')!=task or task.get('kind')!='ending' or task.get('period') not in ('q1','half','q3'):return False
    r=entry.get('result',{});day=task['year']+'-'+{'q1':'03-31','half':'06-30','q3':'09-30'}[task['period']]
    return (r.get('state')==INTERIM_OMITTED and r.get('receipt')==task.get('receipt') and r.get('equity_date')==day and r.get('source')=='stockTotqySttus' and r.get('not_common_share_proof') is True and r.get('ending_proof_version')==ENDING_PROOF_VERSION and re.fullmatch(r'[0-9a-f]{64}',str(r.get('response_sha256',''))) is not None and not any(k in r for k in ('issued','treasury','ending_common_shares','capital_structure_state')))

def ending(data,corp,rc,year,period):
    if data.get('status')!='000': return {'state':'API_'+str(data.get('status','UNKNOWN')) if re.fullmatch(r'\d{3}',str(data.get('status',''))) else 'API_UNEXPECTED'}
    rows=data.get('list',[])
    if not isinstance(rows,list) or not rows or any(not isinstance(x,dict) for x in rows):return {'state':'HOLD_INVALID_RESPONSE'}
    # The official API defines issued = treasury + distributed. A missing
    # treasury cell is not treated as zero: only exact independent arithmetic
    # from two explicit numeric cells may establish it.
    def qty_cell(v):
        if isinstance(v,bool):return None,False
        if v is None or (isinstance(v,str) and v.strip() in ('','-','–','—')):return None,True
        t=str(v).strip()
        if not re.fullmatch(r'(?:[0-9]{1,18}|[0-9]{1,3}(?:,[0-9]{3}){1,5})',t):return None,False
        return int(t.replace(',','')),True
    def qty(x):
        cells=[qty_cell(x.get(k)) for k in ('istc_totqy','tesstk_co','distb_stock_co')]
        if not all(ok for _,ok in cells):return None
        issued,treasury,dist=(v for v,_ in cells)
        if issued is None or dist is None or issued<dist:return None
        if treasury is None:treasury=issued-dist
        return (issued,treasury,dist) if issued==treasury+dist else None
    cls=lambda x:re.sub(r'\s+','',str(x.get('se','')))
    candidates=[r for r in rows if cls(r) in ('보통주','보통주식') and r.get('corp_code')==corp and r.get('rcept_no')==rc]
    if len(candidates)!=1:
        omitted=omitted_interim(rows,corp,rc,year,period) if not candidates else None
        return omitted or {'state':'HOLD_RECEIPT_OR_COMMON_CLASS_AMBIGUOUS'}
    r=candidates[0]; values=qty(r)
    if values is None or values[2]<=0:return {'state':'HOLD_SHARE_ARITHMETIC'}
    issued,treasury,dist=values
    try:d=dt.date.fromisoformat(r['stlm_dt'])
    except (KeyError,TypeError,ValueError):return {'state':'HOLD_PERIOD_DATE'}
    expected={'annual':'12-31','q1':'03-31','half':'06-30','q3':'09-30'}[period]
    if d.isoformat()!=year+'-'+expected:return {'state':'HOLD_PERIOD_DATE'}
    # Each share class is nonnegative. An explicit total issued/distributed
    # equal to the common issued/distributed proves that every other included
    # class has zero issued/distributed (and thus zero treasury). Blank/dash
    # cells do NOT establish zero on their own: the verified total is essential.
    proof='HOLD_TOTAL_OR_OTHER_CLASS_UNCONFIRMED'
    bound=all(x.get('corp_code')==corp and x.get('rcept_no')==rc and x.get('stlm_dt')==d.isoformat() for x in rows)
    totals=[x for x in rows if cls(x) in ('합계','총계','계')]
    others=[x for x in rows if cls(x) not in ('보통주','보통주식','합계','총계','계')]
    def zero_or_unspecified(x):
        if not cls(x):return False
        cells=[qty_cell(x.get(k)) for k in ('istc_totqy','tesstk_co','distb_stock_co')]
        return all(ok and v in (None,0) for v,ok in cells)
    if bound and len(totals)==1 and qty(totals[0])==(issued,treasury,dist) and all(zero_or_unspecified(x) for x in others):
        proof='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
    return {'state':'ENDING_COMMON_SHARE_CANDIDATE','issued':issued,'treasury':treasury,'ending_common_shares':dist,'equity_date':d.isoformat(),'receipt':rc,'source':'stockTotqySttus','capital_structure_state':proof,'ending_proof_version':ENDING_PROOF_VERSION,
            'treasury_basis':'REPORTED' if qty_cell(r.get('tesstk_co'))[0] is not None else 'EXACT_ISSUED_MINUS_DISTRIBUTED'}

def tag(x):return x.tag.split('}')[-1].upper() if isinstance(x.tag,str) else ''
def norm(s):return re.sub(r'\s+','',s).lower()
def weighted_label(value):
    n=norm(value)
    if any(k in n for k in ('희석','증가','감소','dilut')):return False
    if n in ('weightedaveragenumberofordinarysharesoutstanding','weightedaveragenumberofcommonsharesoutstanding'):return True
    return '가중평균' in n and ('보통주' in n or '유통주식' in n) and any(k in n for k in ('주식수','주식의수','보통주수'))


def xml_failure_hint(text, exc):
    # Aggregate hints only: do not expose document text, tags, identifiers or values.
    if exc.code==7:return 'XML_HINT_CODE7_MISMATCHED_TAG'
    if exc.code!=4:return None
    if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]',text):
        return 'XML_HINT_CODE4_FORBIDDEN_CHARACTER_PRESENT'
    line,col=exc.position
    start=0
    for _ in range(max(0,line-1)):
        pos=text.find('\n',start)
        if pos<0:break
        start=pos+1
    pos=start+col
    nearby=text[max(0,pos-32):pos+32]
    if re.search(r'&(?![A-Za-z_:][\w.:-]*;|#[0-9]+;|#x[0-9a-fA-F]+;)',nearby):
        return 'XML_HINT_CODE4_AMPERSAND_NEAR_ERROR'
    return 'XML_HINT_CODE4_OTHER'


def escape_literal_text_ampersands(text):
    """Only escape an unambiguous literal ampersand followed by whitespace in text.
    Never touch numeric content, tags, attributes, entity names, comments or CDATA.
    A fresh full-document strict parse is required; structural errors remain holds.
    """
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',text,re.I):return None,0
    markup=re.compile(r"""<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|</?[A-Za-z_:][\w.:-]*(?:[^<>'"]|"[^"<]*"|'[^'<]*')*>""",re.S)
    parts=[];count=0;pos=0
    while pos<len(text):
        lt=text.find('<',pos)
        if lt<0:lt=len(text)
        segment,n=re.subn(r'&(?=[ \t\r\n])','&amp;',text[pos:lt])
        parts.append(segment);count+=n
        if lt==len(text):break
        m=markup.match(text,lt)
        if m is None:return None,0
        parts.append(m.group(0));pos=m.end()
    return (''.join(parts),count) if count else (None,0)


def strict_xml(raw, failure_hints=None, normalization=None):
    # Never resolve external resources or expand custom entities.
    from defusedxml.common import DefusedXmlException
    from xml.etree.ElementTree import ParseError
    from html.entities import name2codepoint
    try:return ET.fromstring(raw)
    except DefusedXmlException:raise ValueError('XML_SECURITY_BLOCK') from None
    except (ParseError, UnicodeError, LookupError, ValueError):pass
    reasons=set(); hints={}
    encodings=('utf-16',) if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else ('utf-8-sig','cp949','euc-kr')
    if raw.startswith(b'<\x00'): encodings=('utf-16-le',)
    elif raw.startswith(b'\x00<'): encodings=('utf-16-be',)
    for enc in encodings:
        try:txt=raw.decode(enc)
        except UnicodeError:continue
        txt=re.sub(r'^\s*<\?xml[^?]*\?>','',txt,count=1)
        # Convert only known HTML character references in text/attributes;
        # never alter comments, CDATA, processing instructions or DTDs.
        def convert(m):
            token=m.group(0)
            if not token.startswith('&'):return token
            name=token[1:-1]
            if name in ('amp','lt','gt','quot','apos'):return token
            cp=name2codepoint.get(name)
            return f'&#{cp};' if cp is not None else token
        txt=re.sub(r'<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|&[A-Za-z][A-Za-z0-9]+;',convert,txt,flags=re.S)
        try:return ET.fromstring(txt)
        except DefusedXmlException:raise ValueError('XML_SECURITY_BLOCK') from None
        except ParseError as exc:
            reason='XML_PARSE_CODE_'+str(exc.code);reasons.add(reason)
            hint=xml_failure_hint(txt,exc)
            if failure_hints is not None and reason not in hints:
                hints[reason]=hint
            if normalization is not None and hint=='XML_HINT_CODE4_AMPERSAND_NEAR_ERROR':
                normalized,count=escape_literal_text_ampersands(txt)
                if count:
                    try:
                        root=ET.fromstring(normalized,forbid_dtd=True,forbid_entities=True,forbid_external=True)
                    except DefusedXmlException:raise ValueError('XML_SECURITY_BLOCK') from None
                    except (ParseError,UnicodeError,LookupError,ValueError):pass
                    else:
                        normalization['literal_text_ampersands']=count
                        return root
        except (UnicodeError,LookupError,ValueError):reasons.add('XML_ENCODING_ERROR')
    reason=sorted(reasons)[0] if reasons else 'XML_ENCODING_ERROR'
    if failure_hints is not None and hints.get(reason):failure_hints.append(hints[reason])
    raise ValueError(reason)


def row_candidates(root, filename, idx, rc, review_only=False):
    cells=[' '.join(''.join(c.itertext()).split()) for c in root if tag(c) in ('TD','TH','TE','TU')]
    out=[]
    for col,label in enumerate(cells):
        if weighted_label(label):
            vals=[{'column':i,'value':number(v)} for i,v in enumerate(cells) if i!=col and number(v) is not None]
            if vals:
                item={'file':Path(filename).name,'row_index':idx,'label':label[:180],'numeric_cells':vals,'receipt':rc}
                if review_only:item['source']='STRICT_ROW_FRAGMENT_IN_INVALID_XML_REVIEW_ONLY'
                out.append(item)
    return out


def recover_row_fragments(raw, filename, rc):
    # Diagnostic only. Do not repair tags, delete characters, infer cells, or
    # certify any row from a failed document. Reparse the exact text fragment.
    from html.parser import HTMLParser
    encodings=('utf-16',) if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else ('utf-8-sig','cp949','euc-kr')
    if raw.startswith(b'<\x00'):encodings=('utf-16-le',)
    elif raw.startswith(b'\x00<'):encodings=('utf-16-be',)
    text=None
    for enc in encodings:
        try:text=raw.decode(enc);break
        except UnicodeError:continue
    if text is None or re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',text,re.I):return []
    # Bound resource use. No tolerant DOM or external resources are used.
    if len(text)>LIMIT:return []
    offsets=[0]
    offsets.extend(m.end() for m in re.finditer('\n',text))
    close_tag=re.compile(r'</TR\s*>',re.I)
    class Rows(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False);self.start=None;self.idx=0;self.found=[];self.nested=0;self.blocked=False
        def position(self):
            line,col=self.getpos();return offsets[line-1]+col
        def handle_starttag(self,name,attrs):
            if name!='tr':return
            if self.start is not None:
                self.nested+=1;return
            self.start=self.position();self.nested=0
        def handle_startendtag(self,name,attrs):
            pass
        def handle_endtag(self,name):
            if name!='tr' or self.start is None:return
            if self.nested:
                self.nested-=1;return
            pos=self.position();close=close_tag.match(text,pos);start=self.start;self.start=None
            self.idx+=1
            if not close or pos-start>512*1024 or len(self.found)>=100:return
            fragment=text[start:close.end()]
            if not re.search(r'가중|weighted',fragment,re.I):return
            try:node=strict_xml(fragment.encode('utf-8'))
            except (ValueError,UnicodeError):return
            if tag(node)!='TR' or any(tag(x)=='TR' for x in list(node.iter())[1:]):return
            self.found.extend(row_candidates(node,filename,self.idx-1,rc,True))
        def handle_decl(self,decl):self.blocked=True
        def unknown_decl(self,data):self.blocked=True
    parser=Rows()
    try:parser.feed(text);parser.close()
    except (ValueError,AssertionError,UnicodeError):return []
    return [] if parser.blocked else parser.found[:100]


def weighted_candidates(blob,rc):
    if not zipfile.is_zipfile(io.BytesIO(blob)):
        try:
            status=ET.fromstring(blob).findtext('status')
            return {'state':'API_'+status if status and re.fullmatch(r'\d{3}',status) else 'DOCUMENT_NOT_ZIP'}
        except Exception:return {'state':'DOCUMENT_NOT_ZIP'}
    candidates=[]; recovered=[]; parse_errors=0; error_types=Counter(); normalizations=Counter()
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        files=[i for i in z.infolist() if i.filename.lower().endswith('.xml')]
        if not files or len(files)>40 or sum(i.file_size for i in files)>LIMIT:return {'state':'HOLD_DOCUMENT_SIZE'}
        for f in files:
            try:raw=z.read(f)
            except Exception:
                parse_errors+=1;error_types['XML_READ_ERROR']+=1;continue
            hints=[];normalized={}
            try:root=strict_xml(raw,hints,normalized)
            except ValueError as exc:
                parse_errors+=1;reason=str(exc);error_types[reason]+=1
                error_types.update(hints) # Separate diagnostic hints from parse error counts.
                if reason in ('XML_PARSE_CODE_4','XML_PARSE_CODE_7'):
                    # Isolate strictly parseable original rows; never promote partial documents.
                    found=recover_row_fragments(raw,f.filename,rc)
                    recovered.extend(found[:max(0,100-len(recovered))])
                continue
            except Exception:
                parse_errors+=1;error_types['XML_READ_ERROR']+=1;continue
            if normalized:
                normalizations['documents']+=1
                normalizations['literal_text_ampersands']+=normalized['literal_text_ampersands']
            for idx,row in enumerate(e for e in root.iter() if tag(e)=='TR'):
                rows=row_candidates(row,f.filename,idx,rc)
                if normalized:
                    for item in rows:item['source']='FULL_STRICT_XML_LITERAL_AMPERSAND_ESCAPE_REVIEW_ONLY'
                candidates.extend(rows)
                if len(candidates)>=100:return {'state':'HOLD_TOO_MANY_WEIGHTED_ROWS'}
    return {'state':'HOLD_XML_PARSE_INCOMPLETE' if parse_errors else 'WEIGHTED_ROWS_UNREVIEWED' if candidates else 'HOLD_NO_WEIGHTED_ROWS','rows':candidates,'fragment_review_rows':recovered,'xml_parse_errors':parse_errors,'xml_error_types':dict(error_types),'xml_normalization_counts':dict(normalizations),'receipt':rc,'parser_version':PARSER_VERSION}

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None
class Client:
    def __init__(self,key,limit=200,max_seconds=1200,stop_before_kst=False):
        require(type(max_seconds) is int and 0<=max_seconds<=4500,'INVALID_COLLECTION_SECONDS')
        self.key=key;self.calls=0;self.stop=False;self.limit=limit
        self.max_seconds=max_seconds
        if stop_before_kst:
            now=dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
            cutoff=now.replace(hour=17,minute=54,second=0,microsecond=0)
            # No new request after the cutoff; retain a minute for a bounded in-flight request.
            self.max_seconds=min(max_seconds,max(0,int((cutoff-now).total_seconds())))
        self.deadline=time.monotonic()+self.max_seconds
    def stop_reason(self,counts):
        if self.stop:return 'API_STOP_SIGNAL'
        if self.calls>=self.limit:return 'CALL_BUDGET_EXHAUSTED'
        if counts.get('PENDING_BUDGET_OR_STOP',0):
            return 'TIME_BUDGET_EXHAUSTED' if time.monotonic()>=self.deadline else 'PENDING_UNCLASSIFIED'
        return 'NO_BUDGET_PENDING_TASKS' 
    def get(self,endpoint,params):
        require(endpoint in ('stockTotqySttus.json','document.xml'),'INVALID_ENDPOINT')
        if self.stop or self.calls>=self.limit or time.monotonic()>=self.deadline:return None
        self.calls+=1
        try:
            with build_opener(NoRedirect()).open(Request(BASE+endpoint+'?'+urlencode({'crtfc_key':self.key,**params}),headers={'User-Agent':'KRX-v5-share-evidence-full/1'}),timeout=40) as r:
                blob=r.read(LIMIT+1)
            if len(blob)>LIMIT:return None
            return blob
        except Exception:return None # Never print exception or URL (contains API key).
        finally:time.sleep(.25)
    def observe(self,state):
        if state in {'API_010','API_011','API_012','API_020','API_021','API_101','API_800','API_901'}:self.stop=True

def cipher(key):
    require(re.fullmatch(r'[0-9a-fA-F]{64}',key or '') is not None,'MISSING_ARCHIVE_KEY')
    return AESGCM(HKDF(algorithm=hashes.SHA256(),length=32,salt=None,info=AAD).derive(bytes.fromhex(key)))
def seal(payload,key):
    nonce=os.urandom(12);return b'DARTSH2\x00'+nonce+cipher(key).encrypt(nonce,json.dumps(payload,ensure_ascii=False).encode(),AAD)

from v5_evaluation_scope import validate_scope, validate_stage, index
from v5_full_financial_evaluation import load_sources
ELIGIBLE='EVALUATE_COMMON_STOCK_RESEARCH_ONLY'
CACHE_REL='data/v5_share_evidence/cache.aes'


def plan_scope(scope,metrics,link,holds,annual_ending_codes=None):
    universe=validate_scope(scope);day=scope['market_date'];met=index(metrics,'code');held=index(holds,'code');annual_ending_codes=annual_ending_codes or set()
    require(set(met)==set(universe) and all(m['market_date']==day for m in met.values()),'METRICS_SCOPE_MISMATCH')
    by_code={}
    for k,d in link['decisions'].items():
        code=k.split(':')[0]; by_code.setdefault(code,[]).append(d)
    tasks={};rows=[]
    for code,s in sorted(universe.items()):
        state=s['scope_state']; row={'code':code,'market_date':day,'state':state,'task_ids':[]};rows.append(row)
        if state!=ELIGIBLE:continue
        m=met[code];corp=m.get('corp_code');basis=m.get('fs_div')
        if held.get(code,{}).get('reason') in ('EXISTING_CORRECTION_EXCLUSION','IDENTITY_REVIEW') or m.get('annual_state')=='IDENTITY_REVIEW':row['state']='HOLD_DISCLOSURE_OR_IDENTITY';continue
        if not re.fullmatch(r'\d{8}',corp or '') or basis not in ('CFS','OFS'):row['state']='HOLD_CORP_OR_BASIS_MISSING';continue
        # Select the latest recorded receipt per period, including receipts whose financial payload is missing.
        candidates={}
        for d in by_code.get(code,[]):
            y=d.get('year');p=d.get('period');rc=d.get('receipt')
            if d.get('corp_code')!=corp or not isinstance(y,int) or p not in REPORTS or not receipt(rc,day):continue
            if y not in (int(day[:4]),int(day[:4])-1,int(day[:4])-2):continue
            candidates.setdefault((y,p),set()).add(rc)
        if any(len(v)!=1 for v in candidates.values()):row['state']='HOLD_AMBIGUOUS_RECEIPT';continue
        order={'annual':4,'q3':3,'half':2,'q1':1}
        annuals=[k for k in candidates if k[1]=='annual']; annual=max(annuals,default=None)
        interim=[k for k in candidates if k[1]!='annual' and (annual is None or k[0]>annual[0])];current=max(interim,key=lambda k:(k[0],order[k[1]]),default=None)
        prior=(current[0]-1,current[1]) if current else None
        selected=[k for k in (annual,current,prior) if k in candidates]
        if not selected:row['state']='HOLD_FILING_RECEIPT_MISSING';continue
        # Do not bypass a withdrawal by selecting an older receipt. These exact
        # periods are already held in the upstream immutable filing-link review.
        if any(d.get('result') in ('HOLD_ANNUAL_WITHDRAWAL_REVIEW','HOLD_INTERIM_WITHDRAWAL_REVIEW')
               and (d.get('year'),d.get('period')) in selected
               and d.get('receipt') in candidates.get((d.get('year'),d.get('period')),set())
               for d in by_code.get(code,[])):
            row['state']='HOLD_DISCLOSURE_OR_IDENTITY';continue
        latest=current or annual
        for k in selected:
            rc=next(iter(candidates[k])); y,p=k
            kinds=['weighted','ending'] if k==latest or (k==annual and code in annual_ending_codes) else ['weighted']
            for kind in kinds:
                task={'code':code,'corp_code':corp,'fs_div':basis,'receipt':rc,'year':str(y),'period':p,'kind':kind}
                tid=':'.join(task[x] for x in ('code','corp_code','fs_div','receipt','kind'))
                tasks[tid]=task;row['task_ids'].append(tid)
        row['state']='SHARE_EVIDENCE_PLANNED' if annual and current and prior in candidates else 'SHARE_EVIDENCE_PARTIAL_PERIOD_PLAN'
    report={'market_date':day,'scope_sha256':scope['scope_sha256'],'rows':rows}
    report['counts']=validate_stage(scope,report)
    return report,tasks


def load_cache(path,key):
    if not path.exists():return {}
    raw=path.read_bytes();require(raw.startswith(b'DARTSH2\x00') and len(raw)>36,'INVALID_SHARE_CACHE')
    try: payload=json.loads(cipher(key).decrypt(raw[8:20],raw[20:],AAD))
    except Exception:raise ValueError('SHARE_CACHE_AUTHENTICATION_FAILED') from None
    require(payload.get('schema')==1 and isinstance(payload.get('entries'),dict),'SHARE_CACHE_SCHEMA')
    return payload['entries']


def save_cache(path,entries,key):
    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix('.tmp')
    tmp.write_bytes(seal({'schema':1,'entries':entries},key));os.replace(tmp,path)


def reusable(entry,task):
    if not isinstance(entry,dict) or entry.get('task')!=task:return False
    result=entry.get('result',{});state=result.get('state')
    # Only successful evidence or completely parsed immutable document without matches is retained.
    if task['kind']=='ending':return state=='ENDING_COMMON_SHARE_CANDIDATE'
    if result.get('xml_parse_errors')!=0:return False
    if state=='WEIGHTED_ROWS_UNREVIEWED':return True
    return state=='HOLD_NO_WEIGHTED_ROWS' and result.get('parser_version') in (4,5,PARSER_VERSION)


def ampersand_retry_supported(result):
    # Only the newly supported lexical error warrants one early retry of a
    # receipt with v5 metadata. Other failures retain their existing cooldown.
    hints=result.get('xml_error_types',{})
    return (isinstance(hints,dict) and hints.get('XML_HINT_CODE4_AMPERSAND_NEAR_ERROR',0)>0
            and hints.get('XML_PARSE_CODE_4',0)==hints.get('XML_HINT_CODE4_AMPERSAND_NEAR_ERROR',0)
            and not any(v for k,v in hints.items() if k not in (
               'XML_PARSE_CODE_4','XML_HINT_CODE4_AMPERSAND_NEAR_ERROR')))


def cooldown(entry,task,day):
    if not day or not isinstance(entry,dict) or entry.get('task')!=task:return False
    result=entry.get('result',{})
    if result.get('last_failure_state') in ('HOLD_XML_PARSE_INCOMPLETE','HOLD_DOCUMENT_PARSE_ERROR'):
        version=result.get('parser_version',2)
        if version<5 or (version==5 and ampersand_retry_supported(result)):return False
    until=entry.get('retry_after_market_date','')
    return isinstance(until,str) and re.fullmatch(r'20\d{6}',until) is not None and day<until



def collect_task(client,task):
    if task['kind']=='ending':
        raw=client.get('stockTotqySttus.json',{'corp_code':task['corp_code'],'bsns_year':task['year'],'reprt_code':REPORTS[task['period']]})
        try:
            result=ending(json.loads(raw),task['corp_code'],task['receipt'],task['year'],task['period']) if raw else {'state':'HOLD_REQUEST_FAILED'}
            if result['state']==INTERIM_OMITTED:result['response_sha256']=hashlib.sha256(raw).hexdigest()
            return result
        except (TypeError,ValueError,AttributeError):return {'state':'HOLD_INVALID_RESPONSE'}
    raw=client.get('document.xml',{'rcept_no':task['receipt']})
    if not raw:return {'state':'HOLD_REQUEST_FAILED'}
    try:r=weighted_candidates(raw,task['receipt'])
    except Exception:return {'state':'HOLD_DOCUMENT_PARSE_ERROR'}
    r['document_sha256']=hashlib.sha256(raw).hexdigest();return r


XML_FAILURE_STATES={'HOLD_XML_PARSE_INCOMPLETE','HOLD_DOCUMENT_PARSE_ERROR'}


def retry_metadata(task,result,previous,day):
    old=previous.get('result',{}) if isinstance(previous,dict) and previous.get('task')==task else {}
    state=result['state']; old_hash=old.get('document_sha256','')
    old_version=old.get('document_parser_version',old.get('parser_version',0))
    old_doc_state=old.get('last_document_failure_state',old.get('last_failure_state',''))
    metadata={'state':'HOLD_RETRY_METADATA_ONLY','last_failure_state':state,
              'parser_version':PARSER_VERSION,'xml_error_types':result.get('xml_error_types',{}),
              'partial_review_rows':[],'document_sha256':''}
    if task['kind']=='ending':metadata['ending_proof_version']=ENDING_PROOF_VERSION
    delay=7; repeated=False
    digest=result.get('document_sha256','')
    if task['kind']=='weighted' and state in XML_FAILURE_STATES and re.fullmatch(r'[0-9a-f]{64}',digest):
        repeated=old_doc_state in XML_FAILURE_STATES and old_version in (5,PARSER_VERSION) and old_hash==digest
        metadata.update(document_sha256=digest,document_parser_version=PARSER_VERSION,
                        last_document_failure_state=state,
                        partial_review_rows=result.get('rows',[])+result.get('fragment_review_rows',[]))
        if repeated:
            # Exact same failed response under same parser. Do not spend the same budget every week.
            delay=28
            if not metadata['partial_review_rows']:
                metadata['partial_review_rows']=old.get('partial_review_rows',[])
    elif task['kind']=='weighted' and old_doc_state in XML_FAILURE_STATES and re.fullmatch(r'[0-9a-f]{64}',old_hash):
        # A later HTTP/API/ZIP failure does not erase previously collected review-only material.
        metadata.update(document_sha256=old_hash,document_parser_version=old_version,
                        last_document_failure_state=old_doc_state,
                        partial_review_rows=old.get('partial_review_rows',[]),
                        xml_error_types=old.get('xml_error_types',{}))
    metadata['unchanged_invalid_document']=repeated
    retry=dt.datetime.strptime(day,'%Y%m%d').date()+dt.timedelta(days=delay)
    return {'task':task,'result':metadata,'retry_after_market_date':retry.strftime('%Y%m%d')}


def priority_research_codes(scope,metrics,links):
    # Reuse the existing score, not a new screen or a permanent scope reduction.
    from v5_full_grade_strategy import research_score
    met=index(metrics,'code'); result=set()
    for sc in scope['rows']:
        code=sc['code'];m=met[code]
        if sc['scope_state']!=ELIGIBLE:continue
        rec=links['strict_ttm'].get(code,{})
        a=links['inputs'].get(f"{code}:{m.get('year')}:annual",{})
        ac=a.get('accounts',{})
        try:
            if a.get('receipt')!=m.get('annual_receipt') or rec.get('receipts',[None])[0]!=a.get('receipt') or rec.get('fs_div')!='CFS':continue
            # Scope deliberately stores eligibility, not capitalisation; the metrics
            # carry market cap only if provided. Use the exact market CSV in main.
            cap=m.get('_priority_market_cap')
            scored,_=research_score(cap,ac.get('profit'),rec.get('ttm_profit'),ac.get('equity'),ac.get('previous_equity'),ac.get('assets'),ac.get('liabilities'))
            if scored and sum(scored['score_parts'][k] for k in ('roe','owner_equity_leverage','ttm_vs_annual'))>=40:result.add(code)
        except (TypeError,ValueError,IndexError):continue
    return result


def focus_annual_valuation_tasks(root,scope,financial,links,tasks,quality_codes,hashes):
    """Select the missing-capable evidence for the existing annual EPS/BPS
    evaluation, not every planned legacy broker/weighted XML task.
    Recompute the focus each snapshot; cached evidence and complete universe
    planning stay intact. A missing source or EPS is a hold, not a zero.
    """
    from v5_full_pipeline import exact_dart_archive,direct_annual_eps,direct_owner_equity
    from v5_valuation_crosscheck import positive
    day=scope['market_date'];fi=index(financial['rows'],'code')
    def source_for(code,rc):
        found=[x for k,x in links['inputs'].items() if k.split(':')[0]==code and x.get('receipt')==rc
               and x.get('fs_div')=='CFS' and links['decisions'].get(k,{}).get('receipt')==rc
               and not str(links['decisions'][k].get('result','')).startswith('HOLD_')]
        return found[0] if len(found)==1 else None
    active=set();states=Counter()
    for code in sorted(quality_codes):
        f=fi[code];rec=f.get('ttm_receipts',[])
        ar=f.get('annual_receipt')
        if (f.get('state')!='GROWTH_AND_HEALTH_CRITERIA_MET_RESEARCH_ONLY' or
                f.get('financial_evidence_state')!='ANNUAL_AND_TTM_LINKED_RESEARCH_ONLY' or
                len(rec)!=3 or rec[0]!=ar):
            states['HOLD_FOCUS_FINANCIAL_PERIOD']+=1;continue
        annual=source_for(code,ar);cur=source_for(code,rec[1])
        if not annual or not cur or annual.get('period')!='annual' or cur.get('period') not in ('q1','half','q3'):
            states['HOLD_FOCUS_RECEIPT']+=1;continue
        if type(annual.get('year')) is not int or cur.get('year')!=annual['year']+1 or annual.get('corp_code')!=cur.get('corp_code'):
            states['HOLD_FOCUS_FINANCIAL_PERIOD']+=1;continue
        a_raw=exact_dart_archive(root,annual,day,hashes);c_raw=exact_dart_archive(root,cur,day,hashes)
        if a_raw is None or c_raw is None:
            states['HOLD_FOCUS_ARCHIVE']+=1;continue
        eps,eps_state=direct_annual_eps(a_raw)
        if positive(eps) is None:
            # The current annual ratio evaluator cannot yet consume a weighted
            # XML substitute for missing reported EPS. Defer that recovery
            # until its separate safe path is implemented; never retry blindly.
            states[eps_state]+=1;continue
        if any(positive(direct_owner_equity(raw)) is None or direct_owner_equity(raw)!=positive(src.get('accounts',{}).get('equity'))
               for raw,src in ((a_raw,annual),(c_raw,cur))):
            states['HOLD_FOCUS_EQUITY']+=1;continue
        selected=[(tid,t) for tid,t in tasks.items() if t['code']==code and t['kind']=='ending' and t['receipt'] in (ar,rec[1]) and t['fs_div']=='CFS' and t['corp_code']==annual['corp_code']]
        if len(selected)!=2 or {t['receipt'] for _,t in selected}!={ar,rec[1]}:
            states['HOLD_FOCUS_ENDING_PLAN']+=1;continue
        active.update(tid for tid,_ in selected);states['ANNUAL_VALUATION_ENDING_ONLY_READY']+=1
    return active,dict(states)


def run_collection(tasks,entries,client,path,key,day=None,xml_diagnostics=None,priority_codes=None,quality_codes=None,active_task_ids=None):
    counts=Counter();changed=metadata=0;priority_codes=priority_codes or set();quality_codes=quality_codes or set()
    assert quality_codes<=priority_codes
    if active_task_ids is not None:require(set(active_task_ids)<=set(tasks),'FOCUS_TASK_SCOPE_MISMATCH')
    def unresolved_ending_upgrade(entry,task):
        return (day and task['kind']=='ending' and task['code'] in priority_codes
                and entry['result'].get('capital_structure_state')!='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
                and entry.get('capital_structure_upgrade_version',entry['result'].get('ending_proof_version',0))!=ENDING_PROOF_VERSION
                and day>=entry.get('capital_structure_upgrade_retry_after',''))
    def retry_improved_ending(entry,task):
        if not (day and task['kind']=='ending' and task['code'] in priority_codes and isinstance(entry,dict) and entry.get('task')==task):return False
        r=entry.get('result',{})
        return r.get('ending_proof_version',0)!=ENDING_PROOF_VERSION and r.get('last_failure_state') in ('HOLD_SHARE_ARITHMETIC','HOLD_RECEIPT_OR_COMMON_CLASS_AMBIGUOUS')
    def priority(item):
        tid,task=item; prior=entries.get(tid,{})
        prior=prior if isinstance(prior,dict) else {}
        info=prior.get('result',{});info=info if isinstance(info,dict) else {}
        known=prior.get('task')==task and info.get('last_document_failure_state',info.get('last_failure_state')) in XML_FAILURE_STATES
        return (task['kind']!='ending',task['code'] not in quality_codes,task['code'] not in priority_codes,known,tid)
    for tid,task in sorted(tasks.items(),key=priority):
        old=entries.get(tid);old_ok=reusable(old,task)
        if interim_not_reported(old,task):counts['CACHE_REUSED_INTERIM_NOT_REPORTED']+=1;continue
        upgrade=bool(old_ok and unresolved_ending_upgrade(old,task))
        if old_ok and not upgrade:counts['CACHE_REUSED']+=1;continue
        if active_task_ids is not None and tid not in active_task_ids:
            # Defer API work before any request/retry metadata change.
            counts['DEFERRED_NOT_REQUIRED_FOR_ANNUAL_VALUATION']+=1;continue
        if cooldown(entries.get(tid),task,day) and not retry_improved_ending(old,task):counts['PENDING_RETRY_COOLDOWN']+=1;continue
        if client.stop or client.calls>=client.limit or time.monotonic()>=client.deadline:counts['PENDING_BUDGET_OR_STOP']+=1;continue
        before=client.calls;result=collect_task(client,task);client.observe(result['state']);counts[result['state']]+=1
        if xml_diagnostics is not None:
            xml_diagnostics.update(result.get('xml_error_types',{}))
            normalized=result.get('xml_normalization_counts',{})
            if normalized:
                xml_diagnostics['XML_LITERAL_AMPERSAND_FULL_STRICT_DOCUMENTS']+=normalized['documents']
                xml_diagnostics['XML_LITERAL_AMPERSAND_ESCAPED_TOKENS']+=normalized['literal_text_ampersands']
            if result.get('fragment_review_rows'):
                xml_diagnostics['STRICT_FRAGMENT_REVIEW_DOCUMENTS']+=1
                xml_diagnostics['STRICT_FRAGMENT_REVIEW_ROWS']+=len(result['fragment_review_rows'])
        # Only aggregate error codes are public; partial rows stay encrypted.
        # Only valid immutable results count as evidence cache updates. A failed/ambiguous
        # response stores retry metadata only, never substitutes for evidence.
        entry={'task':task,'result':result}
        if upgrade:
            # Preserve existing immutable good numbers. A transport/API failure
            # does not permanently consume the proof upgrade. Retry once after
            # a bounded delay; a conclusive new-version response ends upgrades.
            if client.calls==before:continue
            fields=('issued','treasury','ending_common_shares','receipt','equity_date')
            same=all(result.get(k)==old['result'].get(k) for k in fields)
            if reusable(entry,task) and same:
                entries[tid]={**entry,'capital_structure_upgrade_attempted':True,'capital_structure_upgrade_version':ENDING_PROOF_VERSION};changed+=1
            else:
                state=result['state']
                if state in ('HOLD_REQUEST_FAILED','HOLD_INVALID_RESPONSE') or state.startswith('API_'):
                    next_day=(dt.datetime.strptime(day,'%Y%m%d').date()+dt.timedelta(days=7)).strftime('%Y%m%d')
                    entries[tid]={**old,'capital_structure_upgrade_attempted':True,'capital_structure_upgrade_retry_after':next_day}
                    # Remove an earlier version marker if present; do not mark
                    # this version consumed by a temporary failure.
                    entries[tid].pop('capital_structure_upgrade_version',None)
                else:
                    entries[tid]={**old,'capital_structure_upgrade_attempted':True,'capital_structure_upgrade_version':ENDING_PROOF_VERSION}
                metadata+=1
            save_cache(path,entries,key);continue
        if reusable(entry,task):
            entries[tid]=entry;changed+=1;save_cache(path,entries,key)
        elif interim_not_reported(entry,task):
            entries[tid]=entry;metadata+=1;save_cache(path,entries,key)
        elif day and client.calls>before:
            entries[tid]=retry_metadata(task,result,entries.get(tid),day)
            if xml_diagnostics is not None and entries[tid]['result']['unchanged_invalid_document']:
                xml_diagnostics['XML_UNCHANGED_INVALID_RESPONSE_DEFERRED_28D']+=1
            metadata+=1;save_cache(path,entries,key)
    return counts,changed,metadata


def retry_diagnostic_self_test():
    from tempfile import TemporaryDirectory
    rc='20261113000001'
    task={'code':'000001','corp_code':'12345678','fs_div':'CFS','receipt':rc,'year':'2026','period':'q3','kind':'weighted'}
    row='<TR><TD>가중평균 유통보통주식의 수</TD><TD>1,000</TD></TR>'
    def doc(xml):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:z.writestr('fixture.xml',xml.encode('utf-8'))
        return buf.getvalue()
    def collect(blob):
        out=weighted_candidates(blob,rc);out['document_sha256']=hashlib.sha256(blob).hexdigest();return out
    broken=doc('<DOC>\x01'+row+'</DOC>');result=collect(broken)
    assert result['state']=='HOLD_XML_PARSE_INCOMPLETE' and result['xml_error_types']['XML_HINT_CODE4_FORBIDDEN_CHARACTER_PRESENT']==1
    assert result['fragment_review_rows'][0]['numeric_cells'][0]['value']==1000
    assert collect(doc('<DOC><BAD></OTHER>'+row+'</DOC>'))['xml_error_types']['XML_HINT_CODE7_MISMATCHED_TAG']==1
    literal=collect(doc('<DOC>A & B'+row+'</DOC>'))
    assert literal['state']=='WEIGHTED_ROWS_UNREVIEWED' and literal['xml_parse_errors']==0
    assert literal['xml_normalization_counts']=={'documents':1,'literal_text_ampersands':1}
    assert literal['rows'][0]['numeric_cells'][0]['value']==1000
    assert literal['rows'][0]['source']=='FULL_STRICT_XML_LITERAL_AMPERSAND_ESCAPE_REVIEW_ONLY'
    # No text, digits, or XML structural errors are silently repaired.
    original='<DOC><!--A & B--><![CDATA[C & D]]><P X="OK &amp; Y">A & B</P>'+row+'</DOC>'
    normalized,n=escape_literal_text_ampersands(original)
    assert n==1 and normalized==original.replace('>A & B</P>','>A &amp; B</P>')
    assert strict_xml(original.encode(),normalization={}).find('P').text=='A & B'
    for bad in ('<DOC>A & B<BAD></OTHER>'+row+'</DOC>',
                '<DOC A="A & B">'+row+'</DOC>', '<DOC>A & B\x01'+row+'</DOC>',
                '<DOC>&unknown; A & B'+row+'</DOC>',
                '<!DOCTYPE DOC [<!ENTITY x "bad">]><DOC>&x; A & B'+row+'</DOC>'):
        assert collect(doc(bad))['state']=='HOLD_XML_PARSE_INCOMPLETE'
    nonnumeric=collect(doc('<DOC>A & B'+row.replace('1,000','1 & 000')+'</DOC>'))
    assert nonnumeric['state']=='HOLD_NO_WEIGHTED_ROWS' and not nonnumeric['rows']
    old_amp={'task':task,'result':{'last_failure_state':'HOLD_XML_PARSE_INCOMPLETE','parser_version':5,
        'xml_error_types':{'XML_PARSE_CODE_4':1,'XML_HINT_CODE4_AMPERSAND_NEAR_ERROR':1}},'retry_after_market_date':'20270120'}
    assert not cooldown(old_amp,task,'20261224')
    old_mixed={**old_amp,'result':{**old_amp['result'],'xml_error_types':{**old_amp['result']['xml_error_types'],'XML_PARSE_CODE_7':1}}}
    assert cooldown(old_mixed,task,'20261224')
    old_fixed={**old_amp,'result':{**old_amp['result'],'parser_version':6}}
    assert cooldown(old_fixed,task,'20261224')
    good=collect(doc('<DOC>'+row+'</DOC>'));assert reusable({'task':task,'result':good},task)
    first=retry_metadata(task,result,None,'20261216');assert first['retry_after_market_date']=='20261223' and not first['result']['unchanged_invalid_document']
    # Simulate an actual legacy v5 entry lacking new metadata fields.
    legacy={'task':task,'result':{k:v for k,v in first['result'].items() if k not in ('document_parser_version','last_document_failure_state','unchanged_invalid_document')}}
    repeat=retry_metadata(task,result,legacy,'20261223');assert repeat['retry_after_market_date']=='20270120' and repeat['result']['unchanged_invalid_document']
    assert cooldown(repeat,task,'20270119') and not cooldown(repeat,task,'20270120')
    assert not reusable(repeat,task)
    transient=retry_metadata(task,{'state':'HOLD_REQUEST_FAILED'},legacy,'20261223')
    assert transient['result']['partial_review_rows']==legacy['result']['partial_review_rows'] and transient['result']['document_sha256']==result['document_sha256'] and transient['result']['last_failure_state']=='HOLD_REQUEST_FAILED'
    new=retry_metadata(task,collect(doc('<DOC><A></B>'+row+'</DOC>')),legacy,'20261223');assert new['retry_after_market_date']=='20261230' and not new['result']['unchanged_invalid_document']
    other={**task,'receipt':'20261114000001'}
    assert retry_metadata(other,{'state':'HOLD_REQUEST_FAILED'},legacy,'20261223')['result']['partial_review_rows']==[]
    class Fake:
        def __init__(self):self.calls=0;self.limit=1;self.stop=False;self.deadline=time.monotonic()+20;self.receipts=[]
        def get(self,endpoint,params):self.calls+=1;self.receipts.append(params['rcept_no']);return broken
        def observe(self,state):pass
    with TemporaryDirectory() as d:
        p=Path(d)/'cache.aes';entries={'a':legacy};client=Fake()
        counts,changed,metadata=run_collection({'a':task,'z':other},entries,client,p,'01'*32,'20261223',Counter())
        assert client.receipts==[other['receipt']] and changed==0 and metadata==1 and counts['PENDING_BUDGET_OR_STOP']==1
    print('SHARE_RETRY_DIAGNOSTIC_SELF_TEST_PASS')


def self_test():
    from tempfile import TemporaryDirectory
    from v5_evaluation_scope import build_scope
    day='20261126'; codes=['%06d'%i for i in range(1,10)]
    market=[{'ISU_CD':c,'BAS_DD':day,'MKTCAP':'100000000000' if i<8 else '1','MARKET':'KOSPI'} for i,c in enumerate(codes)]
    cl={'market_date':day,'row_count':9,'rows':[{'ISU_SRT_CD':c,'market':'KOSPI','KIND_STKCERT_TP_NM':'보통주','SECUGRP_NM':'주권'} for c in codes]}
    scope=build_scope(day,market,cl);metrics=[{'code':c,'market_date':day,'corp_code':'12345678','fs_div':'CFS'} for c in codes];decisions={}
    for c in codes[:7]:
        for y,p,rc in [(2025,'annual','20260319000001'),(2026,'q3','20261113000001'),(2025,'q3','20251113000001')]:decisions[f'{c}:{y}:{p}']={'year':y,'period':p,'receipt':rc,'corp_code':'12345678'}
    report,tasks=plan_scope(scope,metrics,{'decisions':decisions},[])
    assert len(report['rows'])==9 and len(tasks)==28 # seven companies, not six
    assert report['rows'][7]['state']=='HOLD_FILING_RECEIPT_MISSING'
    assert report['rows'][8]['state']=='EXCLUDED_MARKET_CAP'
    assert len(plan_scope(scope,metrics,{'decisions':decisions},[{'code':codes[0],'reason':'EXISTING_CORRECTION_EXCLUSION'}])[1])==24
    k=f'{codes[0]}:2026:q3';withdrawn={**decisions,k:{**decisions[k],'result':'HOLD_INTERIM_WITHDRAWAL_REVIEW'}}
    h,ht=plan_scope(scope,metrics,{'decisions':withdrawn},[])
    assert h['rows'][0]['state']=='HOLD_DISCLOSURE_OR_IDENTITY' and len(ht)==24
    task=next(t for t in tasks.values() if t['kind']=='ending');rc=task['receipt']
    data={'status':'000','list':[{'se':'보통주','corp_code':task['corp_code'],'rcept_no':rc,'istc_totqy':'100','tesstk_co':'5','distb_stock_co':'95','stlm_dt':'2026-09-30'}]}
    result=ending(data,task['corp_code'],rc,task['year'],task['period']);assert result['ending_common_shares']==95
    assert result['capital_structure_state']=='HOLD_TOTAL_OR_OTHER_CLASS_UNCONFIRMED'
    drow=data['list'][0]; total={**drow,'se':'합계'}
    proof=ending({'status':'000','list':[drow,total]},task['corp_code'],rc,task['year'],task['period'])
    assert proof['capital_structure_state']=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
    def end(rows):return ending({'status':'000','list':rows},task['corp_code'],rc,task['year'],task['period'])
    blank_common={**drow,'se':'보 통 주','tesstk_co':'-'}
    blank_total={**total,'tesstk_co':'-'}
    empty_class={**drow,'se':'우선주','istc_totqy':'-','tesstk_co':'-','distb_stock_co':'-'}
    res=end([blank_common,blank_total,empty_class])
    assert res['capital_structure_state']=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY' and res['treasury']==5 and res['treasury_basis']=='EXACT_ISSUED_MINUS_DISTRIBUTED'
    zero_common={**blank_common,'distb_stock_co':'100'}
    zero_total={**blank_total,'distb_stock_co':'100'}
    assert end([zero_common,zero_total,empty_class])['treasury']==0
    assert end([blank_common,empty_class])['capital_structure_state'].startswith('HOLD_')
    assert end([blank_common,{**blank_total,'distb_stock_co':'-'}])['capital_structure_state'].startswith('HOLD_')
    assert end([blank_common,{**blank_total,'istc_totqy':'110'}])['capital_structure_state'].startswith('HOLD_')
    assert end([blank_common,blank_total,{**empty_class,'istc_totqy':'1'}])['capital_structure_state'].startswith('HOLD_')
    assert end([{**blank_common,'istc_totqy':'1,00'},blank_total])['state']=='HOLD_SHARE_ARITHMETIC'
    assert end([{**blank_common,'tesstk_co':'unknown'},blank_total])['state']=='HOLD_SHARE_ARITHMETIC'
    assert end([blank_common,blank_total,{**empty_class,'stlm_dt':'2026-06-30'}])['capital_structure_state'].startswith('HOLD_')
    print('EXACT_TOTAL_AND_SHARE_ARITHMETIC_SELF_TEST_PASS 9')
    other={**drow,'se':'우선주','istc_totqy':'1','tesstk_co':'0','distb_stock_co':'1'}
    assert ending({'status':'000','list':[drow,total,other]},task['corp_code'],rc,task['year'],task['period'])['capital_structure_state'].startswith('HOLD_')
    assert ending({'status':'000','list':[drow,{**total,'rcept_no':'20261114000001'}]},task['corp_code'],rc,task['year'],task['period'])['capital_structure_state'].startswith('HOLD_')
    from tempfile import TemporaryDirectory
    legacy_result={k:v for k,v in result.items() if k not in ('capital_structure_state','ending_proof_version','treasury_basis')}
    class Upgrade:
        def __init__(self,body):self.calls=0;self.limit=1;self.stop=False;self.deadline=time.monotonic()+10;self.body=body
        def get(self,*args):self.calls+=1;return self.body
        def observe(self,*args):pass
    with TemporaryDirectory() as tmp:
        cache=Path(tmp)/'cache.aes';key='01'*32
        entries={'x':{'task':task,'result':legacy_result}}
        clt=Upgrade(json.dumps({'status':'000','list':[drow,total]}))
        run_collection({'x':task},entries,clt,cache,key,day,priority_codes={task['code']})
        assert clt.calls==1 and entries['x']['result']['capital_structure_state']=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
        assert entries['x']['capital_structure_upgrade_attempted']
        failed={'x':{'task':task,'result':legacy_result}}
        clt=Upgrade(None);run_collection({'x':task},failed,clt,cache,key,day,priority_codes={task['code']})
        assert failed['x']['result']==legacy_result and failed['x']['capital_structure_upgrade_attempted']
        clt=Upgrade(None);run_collection({'x':task},failed,clt,cache,key,day,priority_codes={task['code']})
        assert clt.calls==0
        next_day=(dt.datetime.strptime(day,'%Y%m%d').date()+dt.timedelta(days=7)).strftime('%Y%m%d')
        clt=Upgrade(json.dumps({'status':'000','list':[drow,total]}))
        run_collection({'x':task},failed,clt,cache,key,next_day,priority_codes={task['code']})
        assert clt.calls==1 and failed['x']['result']['capital_structure_state']=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
        clt=Upgrade(None);run_collection({'x':task},failed,clt,cache,key,next_day,priority_codes={task['code']});assert clt.calls==0
        pre_patch={k:v for k,v in result.items() if k not in ('ending_proof_version','treasury_basis')}
        incomplete={'x':{'task':task,'result':pre_patch,'capital_structure_upgrade_attempted':True}}
        clt=Upgrade(json.dumps({'status':'000','list':[drow,total]}))
        run_collection({'x':task},incomplete,clt,cache,key,day,priority_codes={task['code']})
        assert clt.calls==1 and incomplete['x']['result']['capital_structure_state']=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
        old_failure={'x':{'task':task,'result':{'state':'HOLD_RETRY_METADATA_ONLY','last_failure_state':'HOLD_SHARE_ARITHMETIC'},'retry_after_market_date':'20261220'}}
        clt=Upgrade(json.dumps({'status':'000','list':[drow,total]}))
        run_collection({'x':task},old_failure,clt,cache,key,day,priority_codes={task['code']})
        assert clt.calls==1 and old_failure['x']['result']['capital_structure_state']=='RECEIPT_TOTAL_EQUALS_COMMON_ONLY'
        # Quality-approved companies first, even if identifier sorts later.
        qtask={**task,'code':'999999'};clt=Upgrade(json.dumps({'status':'000','list':[drow,total]}));ordered={}
        run_collection({'a':task,'z':qtask},ordered,clt,cache,key,day,priority_codes={task['code'],qtask['code']},quality_codes={qtask['code']})
        assert clt.calls==1 and 'z' in ordered and 'a' not in ordered
        print('ENDING_PRIORITY_AND_RECOVERY_SELF_TEST_PASS 5')
        # An already reported EPS does not justify a repeated document.xml
        # request. Keep legacy evidence and postpone unrelated candidates.
        weighted={**task,'kind':'weighted'}
        preserved={'task':weighted,'result':{'state':'HOLD_RETRY_METADATA_ONLY','last_failure_state':'HOLD_XML_PARSE_INCOMPLETE'}}
        focused={'w':preserved.copy()}
        clt=Upgrade(json.dumps({'status':'000','list':[drow,total]}))
        counts,changed,metadata=run_collection({'a':task,'z':qtask,'w':weighted},focused,clt,cache,key,day,
            priority_codes={task['code'],qtask['code']},quality_codes={qtask['code']},active_task_ids={'z'})
        assert clt.calls==1 and changed==1 and metadata==0 and focused['w']==preserved
        assert counts['DEFERRED_NOT_REQUIRED_FOR_ANNUAL_VALUATION']==2 and 'a' not in focused
        clt=Upgrade(None);before=dict(focused)
        counts,changed,metadata=run_collection({'a':task,'w':weighted},focused,clt,cache,key,day,active_task_ids=set())
        assert clt.calls==changed==metadata==0 and focused==before
        assert counts=={'DEFERRED_NOT_REQUIRED_FOR_ANNUAL_VALUATION':2}
        print('ANNUAL_VALUATION_FOCUSED_COLLECTION_SELF_TEST_PASS')
    _,extra=plan_scope(scope,metrics,{'decisions':decisions},[],{codes[0]})
    assert len(extra)==len(tasks)+1 and any(t['code']==codes[0] and t['kind']=='ending' and t['period']=='annual' for t in extra.values())
    print('COMMON_ONLY_TOTAL_PROOF_SELF_TEST_PASS')
    assert ending(data,task['corp_code'],'20261114000001',task['year'],task['period'])['state'].startswith('HOLD')
    entry={'task':task,'result':result};assert reusable(entry,task) and not reusable(entry,{**task,'receipt':'20261114000001'})
    with TemporaryDirectory() as d:
        p=Path(d)/'cache.aes';key='01'*32;save_cache(p,{'x':entry},key);assert load_cache(p,key)=={'x':entry}
        try:load_cache(p,'02'*32)
        except ValueError:pass
        else:raise AssertionError('WRONG_KEY_ACCEPTED')
        class Fake:
            calls=0;limit=0;stop=False;deadline=time.monotonic()+10
        counts,changed,metadata=run_collection({'x':task,'y':{**task,'receipt':'20261114000001'}},{'x':entry},Fake(),p,key)
        assert counts=={'CACHE_REUSED':1,'PENDING_BUDGET_OR_STOP':1} and changed==metadata==0
    print('FULL_SHARE_SELF_TEST_PASS 10')
    def doc(xml,enc='utf-8'):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:z.writestr('fixture.xml',xml.encode(enc))
        return buf.getvalue()
    rc='20261113000001'; xml='<DOC><TR><TD>가중평균 유통보통주식의 수</TD><TD>1,000</TD></TR></DOC>'
    r=weighted_candidates(doc(xml),rc);assert r['state']=='WEIGHTED_ROWS_UNREVIEWED' and r['rows'][0]['numeric_cells'][0]['value']==1000
    assert weighted_candidates(doc(xml,'cp949'),rc)['state']=='WEIGHTED_ROWS_UNREVIEWED'
    assert weighted_candidates(doc('<DOC>'),rc)['state']=='HOLD_XML_PARSE_INCOMPLETE'
    assert not weighted_label('희석 가중평균유통보통주식수') and not weighted_label('가중평균 유통보통주식수 증가')
    old={'task':{**task,'kind':'weighted'},'result':{'state':'HOLD_NO_WEIGHTED_ROWS','xml_parse_errors':0}};assert not reusable(old,old['task'])
    assert reusable({**old,'result':{**old['result'],'parser_version':PARSER_VERSION}},old['task'])
    class Failed:
        calls=0;limit=10;stop=False;deadline=time.monotonic()+10
        def get(self,*a):self.calls+=1;return None
        def observe(self,*a):pass
    with TemporaryDirectory() as d:
        p=Path(d)/'cache.aes';entries={};cl=Failed()
        counts,changed,metadata=run_collection({'x':task},entries,cl,p,key,'20261201')
        assert changed==0 and metadata==1 and not reusable(entries['x'],task)
        counts,changed,metadata=run_collection({'x':task},entries,cl,p,key,'20261202')
        assert counts=={'PENDING_RETRY_COOLDOWN':1} and cl.calls==1
        counts,changed,metadata=run_collection({'x':task},entries,cl,p,key,'20261208')
        assert metadata==1 and cl.calls==2
    assert weighted_candidates(doc(xml.replace('1,000','1,000&nbsp;')),rc)['state']=='WEIGHTED_ROWS_UNREVIEWED'
    assert weighted_candidates(doc('<DOC>'),rc)['xml_error_types']
    assert weighted_candidates(doc('<!DOCTYPE DOC [<!ENTITY x "bad">]><DOC>&x;</DOC>'),rc)['state']=='HOLD_XML_PARSE_INCOMPLETE'
    old_failure={'task':task,'result':{'last_failure_state':'HOLD_XML_PARSE_INCOMPLETE'},'retry_after_market_date':'20261220'}
    assert not cooldown(old_failure,task,'20261214')
    old_failure['result']['parser_version']=PARSER_VERSION
    assert cooldown(old_failure,task,'20261214')
    assert weighted_candidates(doc(xml,'utf-16-le'),rc)['state']=='WEIGHTED_ROWS_UNREVIEWED'
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w') as z:
        z.writestr('good.xml',xml);z.writestr('bad.xml','<DOC>')
    partial=weighted_candidates(buf.getvalue(),rc)
    assert partial['state']=='HOLD_XML_PARSE_INCOMPLETE' and partial['rows'] and partial['xml_error_types']
    assert not reusable({'task':old['task'],'result':partial},old['task'])
    print('SHARE_PARSER_COOLDOWN_SELF_TEST_PASS 17')
    # Error 4 and 7 fixtures; unchanged strict behavior and encrypted review only.
    row='<TR><TD>가중평균 유통보통주식의 수</TD><TD>1,000</TD></TR>'
    for broken in ('<DOC>\x01'+row+'</DOC>','<DOC><BAD></OTHER>'+row+'</DOC>'):
        x=weighted_candidates(doc(broken),rc)
        assert x['state']=='HOLD_XML_PARSE_INCOMPLETE' and x['fragment_review_rows'][0]['numeric_cells'][0]['value']==1000
        assert not reusable({'task':old['task'],'result':x},old['task']) and not x['rows']
    badrow=row.replace('1,000','1\x01000')
    assert not recover_row_fragments(badrow.encode(),'bad.xml',rc)
    assert not recover_row_fragments(('<!--'+row+'-->').encode(),'bad.xml',rc)
    assert not recover_row_fragments(('<!DOCTYPE DOC [<!ENTITY x "bad">]>'+row).encode(),'bad.xml',rc)
    assert not recover_row_fragments(('<TR>'+row+'</TR>').encode(),'bad.xml',rc)
    assert reusable({**old,'result':{**old['result'],'parser_version':4}},old['task'])
    assert reusable({**old,'result':{**old['result'],'parser_version':5}},old['task'])
    print('SHARE_XML_FRAGMENT_REVIEW_SELF_TEST_PASS 7')

    client=Client('fixture',200,4500)
    assert client.max_seconds==4500 and client.deadline>time.monotonic()+4490
    assert client.stop_reason({})=='NO_BUDGET_PENDING_TASKS'
    client.calls=200;assert client.stop_reason({})=='CALL_BUDGET_EXHAUSTED'
    client.stop=True;assert client.stop_reason({})=='API_STOP_SIGNAL'
    client=Client('fixture',200,0)
    assert client.get('document.xml',{}) is None and client.calls==0
    assert client.stop_reason({'PENDING_BUDGET_OR_STOP':1})=='TIME_BUDGET_EXHAUSTED'
    try:Client('fixture',200,4501)
    except ValueError:pass
    else:raise AssertionError('UNBOUNDED_DURATION_ACCEPTED')
    print('SHARE_COLLECTION_WINDOW_SELF_TEST_PASS 7')
    retry_diagnostic_self_test()


def main():
    ap=argparse.ArgumentParser();ap.add_argument('--self-test',action='store_true');ap.add_argument('--collect',action='store_true');ap.add_argument('--max-calls',type=int,default=200);ap.add_argument('--max-seconds',type=int,default=1200);ap.add_argument('--stop-before-kst',action='store_true');ap.add_argument('--root',type=Path,default=Path.cwd());ap.add_argument('--out',type=Path,default=Path('/tmp/v5-full-shares'));a=ap.parse_args()
    if a.self_test:self_test();return
    require(1<=a.max_calls<=MAX_CALLS,'INVALID_API_BUDGET')
    require(0<=a.max_seconds<=4500,'INVALID_COLLECTION_SECONDS')
    scope,metrics,link,holds,hashes=load_sources(a.root)
    from v5_full_financial_evaluation import csv_rows
    market=index(csv_rows(a.root/'data/latest.csv'),'ISU_CD')
    priority_codes=priority_research_codes(scope,[{**m,'_priority_market_cap':market[m['code']]['MKTCAP']} for m in metrics],link)
    from v5_full_financial_evaluation import evaluate
    fin=evaluate(scope,metrics,link,holds)
    quality_codes={r['code'] for r in fin['rows'] if r['state']=='GROWTH_AND_HEALTH_CRITERIA_MET_RESEARCH_ONLY'}&priority_codes
    report,tasks=plan_scope(scope,metrics,link,holds,priority_codes)
    focused,focus_states=focus_annual_valuation_tasks(a.root.resolve(),scope,fin,link,tasks,quality_codes,hashes)
    report['annual_valuation_focus_states']=focus_states
    report['annual_valuation_focus_tasks']=len(focused)
    report['collection_policy']='ANNUAL_VALUATION_ENDING_ONLY'
    path=a.root.resolve()/CACHE_REL;calls=changed=metadata=0;counts={};entries={};xml_diagnostics=Counter()
    stop_reason='PLAN_ONLY';effective_seconds=0;started=time.monotonic()
    if a.collect:
        key=os.environ.get('KIS_DATA_ARCHIVE_KEY','');dart=os.environ.get('DART_API_KEY','');require(bool(dart),'MISSING_DART_KEY');cipher(key)
        entries=load_cache(path,key);client=Client(dart,a.max_calls,a.max_seconds,a.stop_before_kst);counts,changed,metadata=run_collection(tasks,entries,client,path,key,scope['market_date'],xml_diagnostics,priority_codes,quality_codes,focused);calls=client.calls;stop_reason=client.stop_reason(counts);effective_seconds=client.max_seconds
        report['priority_research_codes']=len(priority_codes)
        report['priority_quality_codes']=len(quality_codes)
        report['priority_quality_ending_tasks']=sum(t['kind']=='ending' and t['code'] in quality_codes for t in tasks.values())
        report['ending_proof_version']=ENDING_PROOF_VERSION
    report['planned_tasks']=len(tasks);report['api_calls']=calls;report['cache_updates']=changed;report['retry_metadata_updates']=metadata;report['collection_counts']=dict(counts);report['collection_requested']=a.collect;report['xml_error_types']=dict(xml_diagnostics);report['parser_version']=PARSER_VERSION
    report.update(collection_stop_reason=stop_reason,collection_time_budget_seconds=effective_seconds,collection_elapsed_seconds=round(time.monotonic()-started,1))
    report['share_counts_independently_verified']=False;report['investment_decisions_authorized']=False;report['final_buy_signals']=0
    # Publish aggregate counts only; detailed receipt task IDs and evidence are not emitted.
    require(all(sha(a.root.resolve()/rel)==h for rel,h in hashes.items()),'SOURCE_CHANGED_DURING_COLLECTION')
    summary={k:v for k,v in report.items() if k!='rows'};a.out.mkdir(parents=True,exist_ok=True);(a.out/'share_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n');print(json.dumps(summary,ensure_ascii=False))

if __name__=='__main__':main()
