import unittest
from warehouse import DAY, inventory, lookups, media_id, search_evidence, snapshot, tick
def payload(which, **rows):
    assert which
    return {'MediaContainer':rows}
class Plex:
    fail=False
    def get(self, path, **q):
        if self.fail: raise RuntimeError()
        if path=='/library/sections': return payload(path,Directory=[{'key':'1','type':'movie','title':'Films'},{'key':'2','type':'show','title':'TV'}])
        if path.endswith('1/all'):
            return payload(path,Metadata=[{'title':'Film','ratingKey':'1','Guid':[{'id':'tmdb://42'}],'Media':[{'Part':[{'file':'/media/film.mkv','size':99}]}]}],totalSize=1)
        if q['type']==2: return payload(path,Metadata=[{'ratingKey':'2','Guid':[{'id':'tvdb://45'}]}])
        return payload(path,Metadata=[{'ratingKey':str(10+i),'grandparentRatingKey':'2','grandparentTitle':'Series','parentIndex':1,'index':i,'Media':[{'Part':[{'file':'/media/series.mkv','size':111}]}]} for i in (1,2)])

class Radarr:
    def __init__(self): self.scans=[];self.bad=False
    def get(self,path,**query):
        if path.endswith('/system/status'):return {'version':'fixture'}
        if path.endswith('/movie'): return [{'id':123,'tmdbId':42}]
        if path.endswith('/health'): return [{'source':'IndexerHealth','message':'down'}] if self.bad else []
        if path.endswith('/indexer'):return [{'id':1,'protocol':'torrent','enableInteractiveSearch':True}]
        if path.endswith('/release'):self.scans.append(query);return []
        raise AssertionError(path)

class ReportTest(unittest.TestCase):
    def test_physical_bytes_not_duplicated(self):
        files=inventory(Plex())
        self.assertEqual(len(files),2)
        self.assertEqual(len(files[1]['participants']),2)
        self.assertEqual(sum(x['bytes'] for x in files),210)
    def test_one_exact_match_or_unknown(self):
        refs=lookups([dict(id=1,tmdbId=7,imdbId='tt42'),dict(id=2,tmdbId=9,imdbId='tt43')],'movie')
        self.assertEqual(media_id(refs,{'ids':['tmdb://7','imdb://tt42']}),1)
        self.assertIsNone(media_id(refs,{'ids':['tmdb://7','imdb://tt43']}))
    def test_seeded_torrent_mapped_episode_and_quality(self):
        r=dict(protocol='torrent',seeders=4,indexerId=1,downloadUrl='fixture',downloadAllowed=True,quality={'quality':{'name':'SDTV'}},mappedSeriesId=9,fullSeason=True,mappedEpisodeInfo=[{'seasonNumber':1,'episodeNumber':2}])
        self.assertIsNotNone(search_evidence([r],'episode',9,1,2,{1}))
        self.assertIsNone(search_evidence([r],'episode',9,1,3,{1}))
        self.assertIsNone(search_evidence([{**r,'seeders':0}],'episode',9,1,2,{1}))
        self.assertIsNone(search_evidence([{**r,'temporarilyRejected':True}],'episode',9,1,2,{1}))
        self.assertIsNone(search_evidence([{**r,'rejections':['Blocklisted']}],'episode',9,1,2,{1}))
        self.assertIsNone(search_evidence([r],'episode',9,1,2,{2}))
        film={**r,'mappedMovieId':123,'quality':{'quality':{'name':'DVD'}},'rejected':True,'rejections':['Existing file is of equal or better quality']}
        self.assertIsNotNone(search_evidence([film],'movie',123,None,None,{1}))
        self.assertIsNone(search_evidence([film],'movie',124,None,None,{1}))
    def test_empty_never_claims_complete_coverage_and_report_retention(self):
        t=1700000000; p=Plex();r=Radarr();d={};arr={'movie':r}
        tick(d,p,arr,t,1)
        self.assertTrue(all(x['status']=='unknown' for x in snapshot(d,t)['files']))
        tick(d,p,arr,t+500,1);self.assertEqual(len(r.scans),1)
        tick(d,p,arr,t+DAY,1)
        self.assertTrue(all(x['status']=='unknown' for x in snapshot(d,t+DAY)['files']))
        r.bad=True;tick(d,p,arr,t+2*DAY,1)
        self.assertFalse(any(x['status']=='candidate' for x in snapshot(d,t+2*DAY)['files']))
        p.fail=True;tick(d,p,arr,t+3*DAY,1)
        self.assertTrue(snapshot(d,t+3*DAY)['error'])
        self.assertEqual(len(snapshot(d,t+3*DAY)['files']),2)
        self.assertTrue(all(set(x)=={'title','episode','library','bytes','status','reason'} for x in snapshot(d,t+3*DAY)['files']))
    def test_season_search_proves_only_mapped_episodes(self):
        class Sonarr(Radarr):
            def get(self,path,**query):
                if path.endswith('/series'): return [{'id':9,'tvdbId':45}]
                if path.endswith('/episode'):
                    return [{'seasonNumber':1,'episodeNumber':i,'id':i} for i in (1,2)]
                if path.endswith('/release'):
                    self.scans.append(query)
                    return [dict(protocol='torrent',seeders=4,indexerId=1,downloadUrl='fixture',
                      downloadAllowed=True,quality={'quality':{'name':'SDTV'}},mappedSeriesId=9,
                      fullSeason=True,mappedEpisodeInfo=[{'seasonNumber':1,'episodeNumber':2}])]
                return super().get(path,**query)
        now=1700000000; state={}; sonarr=Sonarr()
        tick(state,Plex(),{'episode':sonarr},now,36)
        self.assertEqual(sonarr.scans,[{'seriesId':9,'seasonNumber':1}])
        combined=next(f for f in snapshot(state,now)['files'] if f['library']=='TV')
        self.assertEqual(combined['status'],'unknown')
        self.assertEqual(sum(x['status']=='verified' for x in state['checks'].values()),1)

    def test_partial_tracker_health_keeps_positive_and_rejects_offline_proof(self):
        class Partial(Radarr):
            def get(self,path,**query):
                if path.endswith('/health'):
                    return [{'source':'IndexerLongTermStatusCheck','message':'Indexers unavailable due to failures: Unavailable (Prowlarr)'}]
                if path.endswith('/indexer'):
                    return [dict(id=1,name='Unavailable (Prowlarr)',protocol='torrent',enableInteractiveSearch=True),
                            dict(id=2,name='Online',protocol='torrent',enableInteractiveSearch=True)]
                if path.endswith('/release'):
                    self.scans.append(query)
                    return [dict(protocol='torrent',seeders=4,indexerId=self.indexer,downloadUrl='fixture',
                        downloadAllowed=True,quality={'quality':{'name':'DVD'}},mappedMovieId=123)]
                return super().get(path,**query)
        for i,expected in ((1,'unknown'),(2,'verified')):
            r=Partial(); r.indexer=i; state={}; now=1700000000
            tick(state,Plex(),{'movie':r},now,36)
            self.assertEqual(len(r.scans),1)
            self.assertTrue(state['sources']['movie']['partial'])
            self.assertEqual(state['sources']['movie']['trackers'],1)
            rows=snapshot(state,now)['files']
            self.assertEqual(next(x['status'] for x in rows if x['library']=='Films'),expected)
            self.assertFalse(any(x['status']=='candidate' for x in rows))

if __name__=='__main__':unittest.main()
