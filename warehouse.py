"""Warehousarr: local, read-only media availability reporting."""
import argparse, base64, collections, datetime as dt, fcntl, hashlib, hmac, json, os, pathlib, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

from recovery import capture

ROOT = pathlib.Path(__file__).resolve().parent
DAY = 86400
LIMIT = 32 * 1024 * 1024
API = '/api/v3/'
LABELS = {'movie':'Radarr', 'episode':'Sonarr'}
def stamp(t): return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()
def secret(name):
    p = pathlib.Path('/run/secrets',name)
    return p.read_text().strip() if p.is_file() else None

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None

class Source:
    def __init__(self, name, url, token, header):
        u = urlsplit(url)
        if u.scheme not in ('http','https') or not u.hostname or u.username or u.password or u.query or u.fragment or (not token and name!='plex'):
            raise ValueError(name+' configuration invalid')
        self.name, self.url = name, url.rstrip('/')
        self.headers = {'Accept':'application/json', **({header:token} if token else {})}
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
    def get(self, route, **query):
        target = self.url + route + ('?'+urlencode(query) if query else '')
        with self.opener.open(Request(target, headers=self.headers, method='GET'), timeout=40) as response:
            data = response.read(LIMIT+1)
        if len(data)>LIMIT: raise ValueError('oversize')
        return json.loads(data)

def seq(items):
    if not isinstance(items,list) or any(not isinstance(x,dict) for x in items):
        raise ValueError('Unexpected response')
    return items

def plex_rows(src, path, field, **options):
    offset=0
    seen=set()
    while True:
        body=src.get(path, **options, **{'X-Plex-Container-Start':offset,'X-Plex-Container-Size':100})['MediaContainer']
        rows=seq(body.get(field, []))
        total=body.get('totalSize')
        if not rows:
            if isinstance(total,int) and total>offset: raise ValueError('Plex pagination incomplete')
            return
        for row in rows:
            ident=row.get('ratingKey',row.get('key'))
            if ident is None or ident in seen: raise ValueError('Plex pagination repeated or missing key')
            seen.add(ident)
            yield row
        offset+=len(rows)
        if isinstance(total,int) and offset>=total: return
        if not isinstance(total,int) and len(rows)<100: return

def ids(row):
    return {x['id'] for x in row.get('Guid',[]) if isinstance(x,dict) and isinstance(x.get('id'),str) and re.fullmatch(r'(tmdb|tvdb|imdb)://(?:tt)?[0-9]+',x['id'])}

def inventory(plex):
    files={}
    for lib in seq(plex.get('/library/sections')['MediaContainer'].get('Directory', [])):
        kind={'movie':'movie','show':'episode'}.get(lib.get('type'))
        if not kind: continue
        ref=str(lib.get('key'))
        if not ref.isdecimal(): raise ValueError('Unexpected Plex section')
        route='/library/sections/'+ref+'/all'
        shows={} if kind=='movie' else {str(x['ratingKey']):ids(x) for x in plex_rows(plex,route,'Metadata',type=2,includeGuids=1)}
        for entry in plex_rows(plex,route,'Metadata',type=1 if kind=='movie' else 4,includeGuids=1):
            title=entry.get('title','Untitled') if kind=='movie' else entry.get('grandparentTitle','Unknown series')
            sn,en=entry.get('parentIndex'),entry.get('index')
            label=entry.get('year') if kind=='movie' else (f'S{sn:02}E{en:02} · '+entry.get('title','') if type(sn) is int and type(en) is int else entry.get('title',''))
            lookup=ids(entry) if kind=='movie' else shows.get(str(entry.get('grandparentRatingKey')),set())
            identity={'kind':kind,'ids':sorted(lookup),'season':sn if kind=='episode' else None,'episode':en if kind=='episode' else None}
            for media in entry.get('Media',[]):
                for part in media.get('Part',[]):
                    path=part.get('file')
                    if not isinstance(path,str) or not path.startswith('/'): continue
                    key=hashlib.sha256(path.encode()).hexdigest()
                    valid_size=part.get('size') if type(part.get('size')) is int and part['size']>0 else None
                    rec=files.setdefault(key,{'key':key,'title':title,'episode':str(label or ''),'library':lib.get('title',''),'bytes':valid_size,'participants':[]})
                    if identity not in rec['participants']: rec['participants'].append(identity)
    return list(files.values())

def lookups(rows,kind):
    result=collections.defaultdict(set)
    for row in seq(rows):
        refs={'movie':(('tmdb','tmdbId'),('imdb','imdbId')),'episode':(('tvdb','tvdbId'),)}[kind]
        if type(row.get('id')) is not int or row['id']<=0: continue
        for prefix,field in refs:
            val=row.get(field)
            if val and re.fullmatch(r'(?:tt)?[1-9][0-9]*|tt[0-9]+',str(val)):
                result[prefix+'://'+str(val)].add(row['id'])
    return result

def media_id(refs,ident):
    matches=set().union(*(refs.get(i,set()) for i in ident['ids']))
    return next(iter(matches)) if len(matches)==1 else None

def torrent_indexers(arr):
    configured={x['id']:str(x.get('name','')).strip().casefold() for x in seq(arr.get(API+'indexer'))
        if x.get('enableInteractiveSearch') is True and x.get('protocol')=='torrent' and type(x.get('id')) is int}
    warnings=[str(x.get('message','')) for x in seq(arr.get(API+'health'))
        if 'indexer' in str(x.get('source','')).lower() or 'indexer' in str(x.get('message','')).lower()]
    unavailable=set()
    for warning in warnings:
        if ':' not in warning or not re.search(r'unavailable|failed|failures|disabled|backoff',warning,re.I): continue
        unavailable.update(n.strip().casefold().rstrip('.') for n in warning.split(':',1)[1].split(',') if n.strip())
    # Provider search uses its own blocked-indexer filter. At the report layer
    # also ignore proof from exact indexer names identified as unavailable.
    return {i for i,name in configured.items() if name not in unavailable}, not warnings

def search_evidence(rows,kind,parent,sn,en,indexers):
    for r in seq(rows):
        if (r.get('protocol')!='torrent' or r.get('indexerId') not in indexers
            or type(r.get('seeders')) is not int or r['seeders']<1 or not r.get('downloadUrl') and not r.get('magnetUrl')
            or r.get('downloadAllowed') is not True or r.get('temporarilyRejected') is True): continue
        quality=r.get('quality',{}); quality=quality.get('quality',{}) if isinstance(quality,dict) else {}
        if not isinstance(quality,dict) or not quality.get('name') or quality.get('name','').lower() in ('unknown','raw-hd'): continue
        if any(re.search(r'blocklist|blacklist|password|sample',str(x),re.I) for x in r.get('rejections') or []): continue
        if kind=='movie' and r.get('mappedMovieId')==parent: return 'Seeded release · Radarr'
        if kind=='episode' and r.get('mappedSeriesId')==parent and any(
            x.get('seasonNumber')==sn and x.get('episodeNumber')==en for x in r.get('mappedEpisodeInfo') or [] if isinstance(x,dict)
        ): return ('Mapped season-pack coverage' if r.get('fullSeason') is True else 'Seeded release')+' · Sonarr'
        if kind=='episode' and r.get('mappedSeriesId')==parent and r.get('mappedSeasonNumber')==sn and en in (r.get('mappedEpisodeNumbers') or []):
            return ('Mapped season-pack coverage' if r.get('fullSeason') is True else 'Seeded release')+' · Sonarr'
    return None

def exact_match(r,kind,parent,sn,en):
    if kind=='movie': return r.get('mappedMovieId')==parent
    return r.get('mappedSeriesId')==parent and (
        any(isinstance(x,dict) and x.get('seasonNumber')==sn and x.get('episodeNumber')==en
            for x in r.get('mappedEpisodeInfo') or [])
        or r.get('mappedSeasonNumber')==sn and en in (r.get('mappedEpisodeNumbers') or []))

def verified_no_seeders(rows,kind,parent,sn,en,before,after):
    # Arr's empty list and health endpoint cannot establish a successful query.
    # Require actual exact-match rows with zero seeds from every eligible source,
    # and reject unknown seed counts or contradictory data even from other rows.
    if not before or before!=after: return False
    seen=set()
    for r in rows:
        if not exact_match(r,kind,parent,sn,en): continue
        if r.get('protocol')!='torrent': continue
        if type(r.get('seeders')) is not int or r['seeders']!=0: return False
        indexer=r.get('indexerId')
        if type(indexer) is int and indexer in before: seen.add(indexer)
    return seen==before

def record_miss(old,now):
    first=old.get('firstMiss')
    if type(first) not in (int,float) or not 0<=now-first<=7*DAY:
        first=now
    return {'firstMiss':first,'at':now,'lastAttempt':now,
            'status':'candidate' if now-first>=DAY else 'unknown',
            'reason':'Two verified searches found no seeded match' if now-first>=DAY else 'One verified search found no seeded match'}

def combine(results):
    if any(x[0]=='candidate' for x in results):
        return 'candidate', 'No qualifying release found for at least one item'
    if results and all(x[0]=='verified' for x in results):
        return 'verified', results[0][1] if len(results)==1 else 'All items have mapped releases'
    return 'unknown', next((x[1] for x in results if x[0]=='unknown'),'Not checked')

def atomic(path,value):
    tmp=path.with_suffix('.part')
    with tmp.open('w',encoding='utf-8') as out:
        json.dump(value,out,separators=(',',':'))
        out.flush();os.fsync(out.fileno())
    tmp.replace(path)

def snapshot(state,now):
    out=[]
    for row in state.get('files',[]):
        checks=[]
        for ident in row['participants']:
            x=state.get('checks',{}).get(json.dumps(ident,sort_keys=True),{})
            checks.append((x.get('status','unknown'),x.get('reason','Waiting for a search slot') + (f" · last verified {stamp(x['at'])[:10]}" if x.get('warning') and x.get('status')=='verified' else '')) if now-x.get('at',0)<7*DAY else ('unknown',state.get('sources',{}).get(ident['kind'],{}).get('reason','Search evidence is stale or pending')))
        status,reason=combine(checks)
        if status=='unknown':
            a=[state.get('sources',{}).get(i['kind'],{}) for i in row['participants']]
            degraded=next((x.get('reason') for x in a if x.get('configured') and not x.get('ready')),None)
            if degraded: reason=degraded
            elif any(x.get('partial') for x in a) and 'Waiting' in reason: reason='Partial tracker coverage · waiting for search'
        out.append({**{k:row[k] for k in ('title','episode','library','bytes')},'status':status,'reason':reason})
    out.sort(key=lambda x:({'candidate':0,'unknown':1,'verified':2}[x['status']],x['title'].casefold(),x['episode']))
    return {'mode':'report-only','cataloguedAt':stamp(state['lastCatalogue']) if state.get('lastCatalogue') else None,'error':state.get('error',False),'sources':state.get('sources',{}),'files':out}

def tick(state,plex,arr,now,daily_budget,candidate_tracking=True):
    if not state.get('lastCatalogue') or now-state['lastCatalogue']>=DAY:
        try:
            files=inventory(plex)
            if not files and state.get('files'): raise ValueError('Empty inventory would overwrite a nonempty catalogue')
            state.update(files=files,lastCatalogue=now,error=False)
        except Exception:
            state['error']=True
            return
    if state.get('error'): return
    day=int(now//DAY)
    if state.get('budgetDay')!=day: state.update(budgetDay=day,queries=0)
    health=state.setdefault('sources',{})
    for kind in LABELS:
        api=arr.get(kind)
        if now-health.get(kind,{}).get('at',0)<900 and health.get(kind,{}).get('configured')==bool(api): continue
        result={'at':now,'configured':bool(api),'ready':False,'trackers':0,'reason':'Not connected'}
        if api:
            try:
                version=api.get(API+'system/status').get('version')
                enabled,ok=torrent_indexers(api)
                result.update(ready=bool(enabled),trackers=len(enabled),version=version,partial=not ok,
                    reason='Ready' if enabled and ok else 'Partial tracker coverage' if enabled else 'No reachable trackers reported' if not ok else 'No interactive torrent trackers')
            except Exception: result['reason']='API check failed'
        health[kind]=result
    if state.get('queries',0)>=daily_budget: return
    checks=state.setdefault('checks',{})
    items={json.dumps(i,sort_keys=True):i for row in state['files'] for i in row['participants']}
    state['checks']=checks={k:v for k,v in checks.items() if k in items and not v.get('reason','').endswith(' is not connected')}
    cache={}
    def put(k,status,reason,attempted=True):
        old=checks.get(k,{})
        if status=='unknown' and old.get('status')=='verified':
            checks[k]={**old,'lastAttempt':now,'warning':reason}
        else: checks[k]={'at':now,'lastAttempt':now,'status':status,'reason':reason}
    eligible=[k for k,i in items.items() if health[i['kind']]['ready'] and now-checks.get(k,{}).get('lastAttempt',checks.get(k,{}).get('at',0))>=DAY]
    def search_priority(k):
        old=checks.get(k,{})
        due_confirmation=candidate_tracking and old.get('status')=='unknown' and type(old.get('firstMiss')) in (int,float) and DAY<=now-old['firstMiss']<=7*DAY
        return (not (due_confirmation and state.get('queries',0)%4==0),items[k]['kind']==state.get('lastQueried'),old.get('lastAttempt',old.get('at',0)),k)
    for k in sorted(eligible,key=search_priority)[:20]:
        ident=items[k];kind=ident['kind'];api=arr[kind]
        try:
            if kind not in cache:
                cache[kind]=lookups(api.get(API+('movie' if kind=='movie' else 'series')),kind)
            refs=cache[kind]
            parent=media_id(refs,ident)
            if parent is None: put(k,'unknown','No unique match in '+LABELS[kind]);continue
            related=[k]
            if kind=='movie': query={'movieId':parent}
            else:
                sn,en=ident['season'],ident['episode']
                if type(sn) is not int or type(en) is not int: put(k,'unknown','Episode mapping is ambiguous');continue
                episodes=seq(api.get(API+'episode',seriesId=parent))
                known=collections.Counter((e.get('seasonNumber'),e.get('episodeNumber')) for e in episodes if type(e.get('id')) is int and e['id']>0)
                if known[sn,en]!=1: put(k,'unknown','No unique episode match');continue
                season_key=f'{parent}:{sn}'
                season_runs=state.setdefault('seasonSearches',{})
                if now-season_runs.get(season_key,0)>=7*DAY:
                    query={'seriesId':parent,'seasonNumber':sn}
                    related=[j for j,i in items.items() if i['kind']=='episode' and i['season']==sn and known[sn,i['episode']]==1 and media_id(refs,i)==parent]
                    season_runs[season_key]=now
                else:
                    query={'episodeId':next(e['id'] for e in episodes if e.get('seasonNumber')==sn and e.get('episodeNumber')==en and type(e.get('id')) is int and e['id']>0)}
            enabled,ok=torrent_indexers(api)
            if not enabled:
                put(k,'unknown','No tracker confirmed ready')
                health[kind].update(ready=False,trackers=0,partial=not ok,reason='No reachable trackers reported' if not ok else 'No interactive torrent trackers')
                return
            state['queries']=state.get('queries',0)+1
            state['lastQueried']=kind
            rows=seq(api.get(API+'release',**query))
            after,ok=torrent_indexers(api)
            trusted=enabled & after
            partial=not ok or after!=enabled
            health[kind].update(ready=bool(after),trackers=len(after),partial=partial,
                reason='Partial tracker coverage' if after and partial else 'Ready' if after else 'No reachable trackers reported')
            for j in related:
                i=items[j]
                proof=search_evidence(rows,kind,parent,i['season'],i['episode'],trusted)
                if proof: put(j,'verified',proof)
                elif candidate_tracking and (kind=='movie' or 'episodeId' in query) and verified_no_seeders(rows,kind,parent,i['season'],i['episode'],enabled,after):
                    old=checks.get(j,{})
                    if old.get('status')!='verified' or now-old.get('at',0)>=7*DAY:
                        checks[j]=record_miss(old,now)
                    else:
                        put(j,'unknown','Previous seeded match may no longer be available')
                elif j==k or 'episodeId' in query or kind=='movie':
                    put(j,'unknown','Partial tracker coverage · no replacement verified' if partial else 'Result coverage could not be confirmed' if not rows else 'No playable replacement verified')
            return
        except Exception:
            put(k,'unknown','Could not complete the tracker check')
            return

TYPES={'/':('index.html','text/html; charset=utf-8'),'/app.js':('app.js','text/javascript'),'/style.css':('style.css','text/css'),'/logo.svg':('logo.svg','image/svg+xml')}
def serve(data,demo=False,budget=36):
    data.mkdir(parents=True,exist_ok=True,mode=0o700)
    lock=(data/'writer.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    state_file, report_file=data/'state.json', data/'report.json'
    if not demo:
        def connect(name, header):
            url=os.environ.get(name.upper()+'_URL');key=secret(name+'_token')
            if url and not key: raise SystemExit('Missing token for '+name)
            return Source(name,url,key,header) if url and key else None
        plex=connect('plex','X-Plex-Token')
        if not plex: raise SystemExit('Configure the Plex URL and authorized catalogue access first.')
        arr={'movie':connect('radarr','X-Api-Key'),'episode':connect('sonarr','X-Api-Key')}
        password=secret('ui_password')
        if not password: raise SystemExit('A private UI password is required.')
        def worker():
            state=json.loads(state_file.read_text()) if state_file.is_file() else {}
            reported=None
            logged_query=None
            recovery_checked=None
            while True:
                now=time.time()
                try:
                    tick(state,plex,arr,now,budget)
                    atomic(state_file,state)
                    if not state.get('error') and state.get('lastCatalogue') != recovery_checked:
                        try:
                            path,created=capture(state,data/'recovery-snapshots')
                            if created: print('Recovery snapshot saved:',path.name,flush=True)
                        except Exception as error:
                            print('Recovery snapshot retained:',type(error).__name__,flush=True)
                        recovery_checked=state.get('lastCatalogue')
                    report=snapshot(state,now)
                    atomic(report_file,report)
                    marker=(report['cataloguedAt'],report['error'],tuple((k,x.get('ready'),x.get('reason')) for k,x in report.get('sources',{}).items()))
                    current_query=(state.get('budgetDay'),state.get('queries',0))
                    if current_query!=logged_query and current_query[1]:
                        print(f"Tracked searches today: {current_query[1]}; verified files: {sum(x['status']=='verified' for x in report['files'])}",flush=True)
                        logged_query=current_query
                    if marker!=reported:
                        print(f"Catalogue: {len(report['files'])} files; incomplete={report['error']}; refreshed={report['cataloguedAt']}",flush=True)
                        for k,x in report.get('sources',{}).items():
                            print(f"{LABELS[k]}: {x['reason']}; version={x.get('version','—')}; interactive trackers={x['trackers']}",flush=True)
                        reported=marker
                except Exception as error:
                    print('Report cycle failed:',type(error).__name__,flush=True)
                time.sleep(300)
        threading.Thread(target=worker,daemon=True).start()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            if not demo and password:
                expected='Basic '+base64.b64encode(('warehouse:'+password).encode()).decode()
                if not hmac.compare_digest(self.headers.get('Authorization','').encode(),expected.encode()):
                    self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Warehousarr"');self.end_headers();return
            if self.path=='/api/report':
                raw=(ROOT/'demo.json').read_bytes() if demo else report_file.read_bytes() if report_file.is_file() else b'{"mode":"report-only","files":[]}'
                mime='application/json'
            elif self.path in TYPES:
                f,mime=TYPES[self.path];raw=(ROOT/f).read_bytes()
            else: self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Cache-Control','no-store')
            self.send_header('Content-Security-Policy',"default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Length',str(len(raw)));self.end_headers()
            self.wfile.write(raw)
    ThreadingHTTPServer(('127.0.0.1' if demo or not password else '0.0.0.0',8766),Handler).serve_forever()

if __name__=='__main__':
    os.umask(0o077)
    ap=argparse.ArgumentParser();ap.add_argument('--data',type=pathlib.Path,default=pathlib.Path('/state'));ap.add_argument('--demo',action='store_true')
    ap.add_argument('--budget',type=int,default=36)
    args=ap.parse_args()
    if not 1<=args.budget<=120: ap.error('--budget must be 1–120')
    serve(args.data,args.demo,args.budget)
