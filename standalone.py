from pathlib import Path
from urllib.parse import urlparse, parse_qs
import json
import math
import os
import uuid
import threading
import shutil
import time
import subprocess
import storage
import ytdl
import yt_dlp
from fastapi import HTTPException

SOURCE_HEIGHTS=(360,480,720,1080,1440,2160)
DEFAULT_SOURCE_HEIGHT=1080
# Ingestion-only limits. They do not cap analysis, clipping or export.
CONCURRENT_FRAGMENT_DOWNLOADS=4
MAX_DOWNLOAD_ATTEMPTS=2
TRANSIENT_MARKERS=('temporary failure','connection reset','connection timed out','timed out','readtimeout',
                   'socket.timeout','unexpected eof','incomplete read','http error 5','fragment','content too short')


def _bounded_int(name,default,low,high):
    try:value=int(os.environ.get(name,default))
    except (TypeError,ValueError):return default
    return max(low,min(high,value))


def stall_seconds():
    """Configurable inactivity threshold; a slow but advancing download is not stalled."""
    return _bounded_int('SC_DOWNLOAD_STALL_SECONDS',120,30,900)


def watchdog_seconds():
    return _bounded_int('SC_DOWNLOAD_WATCHDOG_SECONDS',5,1,30)


def source_key(url):
    """Canonical YouTube identity, so tracking parameters do not create duplicate downloads."""
    try:parsed=urlparse(str(url))
    except ValueError:return str(url)
    host=(parsed.hostname or '').lower();video_id=''
    if host=='youtu.be':video_id=parsed.path.strip('/').split('/')[0]
    elif host in ('youtube.com','www.youtube.com','m.youtube.com'):
        video_id=(parse_qs(parsed.query).get('v') or [''])[0]
        if not video_id:
            parts=[part for part in parsed.path.split('/') if part]
            if len(parts)>=2 and parts[0] in ('shorts','embed','live'):video_id=parts[1]
    return 'youtube:'+video_id if video_id else str(url)


def source_validation(path,meta):
    """Validate a completed download without re-encoding or changing it."""
    size=Path(path).stat().st_size
    duration=float(meta.get('duration') or 0)
    width=int(meta.get('w') or 0);height=int(meta.get('h') or 0)
    if size<=0:raise RuntimeError('Download produced an empty file. Upload the original MP4 instead.')
    if not math.isfinite(duration) or duration<=0:raise RuntimeError('Downloaded source has no readable duration. Upload the original MP4 instead.')
    if width<=0 or height<=0:raise RuntimeError('Downloaded source has no readable video stream. Upload the original MP4 instead.')
    audio_codec=''
    try:
        result=subprocess.run(['ffprobe','-v','error','-select_streams','a:0','-show_entries','stream=codec_name','-of','default=nw=1:nk=1',str(path)],capture_output=True,text=True,timeout=60)
        audio_codec=(result.stdout or '').strip()
    except (OSError,subprocess.SubprocessError):pass
    return {'bytes':size,'duration_seconds':round(duration,3),'width':width,'height':height,'audio_codec':audio_codec or None}


def live_state(url):
    """Read live state without downloading. Network/metadata failure is not treated as live."""
    try:
        with ytdl.YDL({'quiet':True,'no_warnings':True,'skip_download':True,'noplaylist':True,'socket_timeout':15,'retries':1}) as reader:
            info=reader.extract_info(url,download=False)
    except Exception:
        return None
    if info.get('is_live') or info.get('live_status')=='is_live':
        return 'live'
    if info.get('live_status')=='is_upcoming':
        return 'upcoming'
    return 'finished'


def is_transient(error):
    text=str(error).lower()
    return any(marker in text for marker in TRANSIENT_MARKERS)
def source_height(value):
    """Validated source download cap. Anything unknown falls back to 1080p."""
    try:h=int(value)
    except (TypeError,ValueError):return DEFAULT_SOURCE_HEIGHT
    return h if h in SOURCE_HEIGHTS else DEFAULT_SOURCE_HEIGHT
def source_format(h):
    """yt-dlp format for a source up to h pixels tall. YouTube serves H.264 only up to 1080p; above that it is VP9/AV1."""
    h=source_height(h)
    # Never fall back to a progressive mp4 early: YouTube's ready-made mp4 stops at 720p, which is how "1080p" silently became 720p.
    if h>1080:return f'bv*[height<={h}]+ba/b[height<={h}]/b'
    return f'bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/bv*[height<={h}]+ba/b[height<={h}]/b'
def quality_label(h):return '4K' if h>=2160 else f'{h}p'
FULL_TIMELINE='full_timeline'   # every uploaded or imported source is processed from first frame to last
from highlights import rank
import curation
import learn
import smart
from previews import prepare
from fastapi.responses import FileResponse

def allowed(url):
    parsed=urlparse(url);host=(parsed.hostname or '').lower()
    return parsed.scheme in ('http','https') and not parsed.username and not parsed.password and (host in ('youtu.be','youtube.com','www.youtube.com','m.youtube.com','twitch.tv','www.twitch.tv','clips.twitch.tv','kick.com','www.kick.com')) and parsed.port in (None,80,443)

def attach(app,DATA,state,probe):
    lock=threading.Lock()
    active_downloads={}
    controls={}
    def save(job,record):
        with lock:
            record={**state.get(job,{}),**record}
            state[job]=record
            temp=DATA/(job+'.state.tmp');temp.write_text(json.dumps(record),encoding='utf-8');temp.replace(DATA/(job+'.state.json'))
    # Completed work survives a restart; active work reports interruption.
    for f in DATA.glob('*.state.json'):
        try:
            record=json.loads(f.read_text(encoding='utf-8'));job=f.name.split('.')[0]
            if record.get('status') in ('running','queued'):
                record.update(status='error',error='Studio restarted during processing. Please retry.')
            state[job]=record
        except (ValueError,OSError):pass
    def source_path(id):
        if not id or not id.isalnum():raise HTTPException(400,'Upload or import a video first.')
        p=DATA/(id+'.mp4')
        if not p.exists():raise HTTPException(404,'Source video is unavailable.')
        return p
    def download(url,job,height=DEFAULT_SOURCE_HEIGHT):
        height=source_height(height);key=source_key(url)
        with lock:
            if job in active_downloads:raise RuntimeError('This import is already downloading.')
            for other,other_key in active_downloads.items():
                if other_key==key:raise RuntimeError('This video is already downloading in another job. Wait or cancel that job.')
            active_downloads[job]=key
        control={'cancel':False,'abort':False}
        controls[job]=control
        directory=storage.PROCESSING/job
        staged=directory/(job+'.import.partial.mp4')
        target=storage.ORIGINAL_VIDEOS/(job+'.mp4')
        legacy=DATA/(job+'.mp4')
        last_persist=[0.0]
        beat={'t':time.monotonic(),'bytes':0,'on':True}
        try:
            if state.get(job,{}).get('cancel_requested'):raise RuntimeError('Download canceled by user.')
            live=live_state(url)
            if live=='live':raise RuntimeError('This stream is live right now. Use live clipping, or wait until it ends and import the finished video.')
            if live=='upcoming':raise RuntimeError('This stream has not started yet. Wait for it to finish, then import the video.')

            # Safe reuse: tracking-parameter and watch/shorts/live variants of the same
            # YouTube video count as one source. No time window and no cross-user reuse.
            for f in DATA.glob('*.request.json'):
                try:
                    rec=json.loads(f.read_text())
                    candidates=[value for value in (rec.get('canonical_url'),rec.get('url')) if value]
                    if not any(source_key(candidate)==key for candidate in candidates):continue
                    if rec.get('height',720)<height or rec.get('window'):continue
                    stem=f.name.split('.')[0]
                    cached=storage.ORIGINAL_VIDEOS/(stem+'.mp4')
                    if not cached.exists():
                        cached=DATA/(stem+'.mp4')
                    if not cached.exists():continue
                    meta=probe(cached);validation=source_validation(cached,meta)
                    if cached.parent!=storage.ORIGINAL_VIDEOS:
                        storage.publish_file(cached,storage.ORIGINAL_VIDEOS/(stem+'.mp4'))
                        cached=storage.ORIGINAL_VIDEOS/(stem+'.mp4')
                    if not legacy.exists():storage.publish_file(cached,legacy)
                    save(job,{'status':'reused_cache','download_status':'reused_cache','download_path':str(cached),
                              'source_validation':validation,'stall_detected':False,'message':'Reused the saved original video.','stage':'Reused the saved original video.'})
                    return stem,cached
                except (OSError,ValueError,subprocess.SubprocessError,RuntimeError):pass

            directory.mkdir(parents=True,exist_ok=True)
            def progress(event):
                if control['cancel'] or control['abort'] or state.get(job,{}).get('cancel_requested'):
                    raise RuntimeError('Download canceled by user.' if control['cancel'] or state.get(job,{}).get('cancel_requested') else 'Download stopped after a genuine stall.')
                if event.get('status')=='downloading':
                    got=int(event.get('downloaded_bytes') or 0)
                    total=int(event.get('total_bytes') or event.get('total_bytes_estimate') or 0)
                    info=event.get('info_dict') or {};kind='video' if info.get('vcodec') not in (None,'none') else 'audio'
                    shown=f"{info.get('height')}p" if info.get('height') else quality_label(height)
                    speed=event.get('speed') or 0;eta=event.get('eta');now=time.monotonic()
                    # Only a real byte increase refreshes the heartbeat. Repeated hook
                    # callbacks with no new bytes do not hide a genuine stall.
                    if got>beat['bytes']:beat['t']=now;beat['bytes']=got
                    msg=f'Downloading {shown} {kind}: {got/1048576:.0f}'+(f' / {total/1048576:.0f}' if total else '')+' MB'+(f' · {speed/1048576:.1f} MB/s' if speed else '')+(f' · {int(eta)//60}m {int(eta)%60:02d}s left' if eta else '')
                    fields={'message':msg,'stage':msg,'progress':min(.3,got/total*.3) if total else .1,
                            'download_status':'downloading','downloaded_bytes':got,'total_bytes':total or None,
                            'speed_bytes_per_second':round(float(speed),1) if speed else None,
                            'eta_seconds':round(float(eta),1) if eta else None,
                            'format_note':info.get('format_note') or info.get('format_id') or None,
                            'stall_detected':False}
                    state[job].update(fields)
                    if now-last_persist[0]>=5:save(job,fields);last_persist[0]=now
                elif event.get('status')=='finished':
                    save(job,{'message':'Merging source video','stage':'Merging source video','download_status':'merging','stall_detected':False})

            options={'noplaylist':True,'format':source_format(height),
                     'outtmpl':str(directory/'source.%(ext)s'),'merge_output_format':'mp4','continuedl':True,
                     'socket_timeout':15,'retries':2,'fragment_retries':2,'extractor_retries':1,
                     'concurrent_fragment_downloads':CONCURRENT_FRAGMENT_DOWNLOADS,
                     'progress_hooks':[progress],'quiet':True,'no_warnings':True}
            def watchdog():
                reported=False
                while beat['on']:
                    time.sleep(watchdog_seconds())
                    if not beat['on'] or control['cancel'] or control['abort'] or state.get(job,{}).get('cancel_requested'):return
                    idle=time.monotonic()-beat['t']
                    if idle>=stall_seconds() and not reported:
                        msg=f'No new download data for {int(idle)} s (last confirmed {beat["bytes"]/1048576:.0f} MiB). Recovery is limited; retry with another network or upload the MP4.'
                        save(job,{'message':msg,'stage':msg,'stall_detected':True,'download_status':'stalled'})
                        reported=True
                    if reported and idle>=stall_seconds()+60 and not control['abort']:
                        control['abort']=True
                        save(job,{'status':'error','stage':'Download failed','message':'Download stalled; recovery did not resume it.',
                                  'error':'Download stalled after no new bytes. Retry safely or upload the MP4.',
                                  'download_status':'stall_failed','stall_detected':True})
            threading.Thread(target=watchdog,daemon=True).start()
            try:
                last_error=None
                for attempt in range(1,MAX_DOWNLOAD_ATTEMPTS+1):
                    if control['cancel'] or control['abort'] or state.get(job,{}).get('cancel_requested'):
                        raise RuntimeError('Download canceled by user.' if not control['abort'] else 'Download stopped after a genuine stall.')
                    save(job,{'download_status':'starting' if attempt==1 else 'retrying','attempt':attempt,
                              'message':f'Downloading source ({quality_label(height)}) · attempt {attempt}/{MAX_DOWNLOAD_ATTEMPTS}',
                              'stage':f'Downloading source ({quality_label(height)}) · attempt {attempt}/{MAX_DOWNLOAD_ATTEMPTS}',
                              'stall_detected':False})
                    try:
                        with ytdl.YDL(options) as downloader:downloader.download([url])
                        last_error=None;break
                    except Exception as error:
                        last_error=error
                        if control['cancel'] or control['abort'] or state.get(job,{}).get('cancel_requested'):raise
                        if ytdl.is_blocked(error) or 'live right now' in str(error):raise
                        if attempt<MAX_DOWNLOAD_ATTEMPTS and is_transient(error):
                            time.sleep(min(2*attempt,5));continue
                        raise
                if last_error is not None:raise last_error
            finally:beat['on']=False
            if control['cancel'] or state.get(job,{}).get('cancel_requested'):raise RuntimeError('Download canceled by user.')
            if control['abort']:raise RuntimeError('Download stopped after a genuine stall.')
            src=next((p for p in directory.iterdir() if p.suffix in ('.mp4','.mkv','.webm')),None)
            if src is None:raise RuntimeError('Download produced no playable file. Upload the original MP4 instead.')
            if src.suffix=='.mp4':shutil.move(str(src),str(staged))
            else:
                # VP9/AV1 (4K) usually arrives as mkv/webm: remux losslessly first; re-encode only if that fails.
                result=subprocess.run(['ffmpeg','-y','-v','error','-i',str(src),'-c','copy','-movflags','+faststart','-f','mp4',str(staged)],capture_output=True,text=True,timeout=3600)
                if result.returncode:
                    staged.unlink(missing_ok=True)
                    result=subprocess.run(['ffmpeg','-y','-v','error','-i',str(src),'-c:v','libx264','-preset','fast','-crf','22','-c:a','aac','-movflags','+faststart','-f','mp4',str(staged)],capture_output=True,text=True,timeout=3600)
                    if result.returncode:raise RuntimeError(result.stderr[-500:])
            meta=probe(staged);validation=source_validation(staged,meta)
            publish_mode=storage.publish_file(staged,target)
            if not legacy.exists():storage.publish_file(target,legacy)
            (DATA/(job+'.request.json')).write_text(json.dumps({'url':url,'canonical_url':key,'height':height,'window':None,
                                                                 'coverage':FULL_TIMELINE,'validation':validation,
                                                                 'download_path':str(target),'publish_mode':publish_mode}),encoding='utf-8')
            shutil.rmtree(directory,ignore_errors=True)
            save(job,{'download_status':'complete','download_path':str(target),'source_validation':validation,
                      'stall_detected':False,'error':None,'message':'Source downloaded and validated.','stage':'Source downloaded and validated.'})
            return job,target
        except Exception as error:
            canceled=control['cancel'] or state.get(job,{}).get('cancel_requested')
            if state.get(job,{}).get('status')!='error':
                save(job,{'download_status':'canceled' if canceled else 'error',
                          'message':'Download canceled; partial source preserved.' if canceled else str(error)[-500:],
                          'stage':'Cancelled' if canceled else 'Download failed'})
            raise
        finally:
            with lock:
                active_downloads.pop(job,None)
                controls.pop(job,None)

    def new_source(body):
        url=str(body.get('url','')).strip()
        if url:
            try:valid=allowed(url)
            except ValueError:valid=False
            if not valid:raise HTTPException(400,'Paste a full YouTube, Twitch or Kick video URL.')
            return url,None
        id=str(body.get('id',''));return '',source_path(id)

    def cancel_import(job:str):
        record=state.get(job)
        if not record:raise HTTPException(404,'Import job not found.')
        if record.get('status') not in ('running','queued'):raise HTTPException(409,'Only a running import can be canceled.')
        control=controls.get(job)
        if control is not None:control['cancel']=True
        save(job,{'status':'canceled','stage':'Cancelled','message':'Download cancellation requested; partial source is preserved.',
                  'error':None,'cancel_requested':True,'download_status':'canceled'})
        return {'job':job,'status':'canceled'}

    app.neon={'download':download,'save':save,'new_source':new_source,'cancel_import':cancel_import}

    @app.get('/healthz')
    def health():
        import compat
        return {'ok':True,'engine':'standalone','peakcut_required':False,'ffmpeg':compat.ffmpeg_ready()}

    @app.post('/link')
    def import_link(body:dict):
        url,_=new_source(body)
        if not url:raise HTTPException(400,'Paste a video link.')
        job=uuid.uuid4().hex;save(job,{'status':'running','stage':'Importing full video','message':'Importing the entire source video; every timestamp will be analyzed.','preview_status':'loading','url':url,'coverage':FULL_TIMELINE})
        def preview_work():
            try:prepare(url,job,DATA,probe,lambda fields:save(job,fields))
            except Exception as error:save(job,{'preview_status':'unavailable','preview_error':'Early frames unavailable; full download continues. '+str(error)[-150:]})
        threading.Thread(target=preview_work,daemon=True).start()
        def work():
            try:
                if state.get(job,{}).get('cancel_requested'):
                    save(job,{'status':'canceled','stage':'Cancelled','message':'Download canceled before it started.','download_status':'canceled'});return
                id,p=download(url,job,body.get('source_height'))
                if state.get(job,{}).get('cancel_requested'):return
                save(job,{'status':'done','id':id,'coverage':FULL_TIMELINE,'error':None,
                          'message':'Import complete.','stage':'Import complete',**probe(p)})
            except Exception as error:
                if state.get(job,{}).get('cancel_requested'):
                    save(job,{'status':'canceled','stage':'Cancelled','message':'Download canceled; partial source preserved.','error':None,'download_status':'canceled'})
                else:save(job,{'status':'error','error':'Import failed. Try the original MP4. '+str(error)[-500:],'download_status':'error'})
        threading.Thread(target=work,daemon=True).start();return {'job':job}

    @app.post('/cancel/{job}')
    def cancel_route(job:str):return cancel_import(job)

    @app.get('/preview/{job}/{index}')
    def preview_file(job:str,index:int):
        if not job.isalnum() or not 0<=index<4:raise HTTPException(404)
        p=DATA/(job+'-preview')/(str(index)+'.jpg')
        if not p.exists():raise HTTPException(404)
        return FileResponse(p,media_type='image/jpeg')

    @app.post('/analyze')
    def analyze(body:dict):
        url,src=new_source(body);b_lang=body.get('language') or None
        mode=body.get('mode','strong')
        if mode not in ('fast','deep','strong'):raise HTTPException(400,'Choose Fast, Deep or Strong analysis mode.')
        profile=body.get('moment_profile',curation.DEFAULT_PROFILE)
        if profile not in curation.PROFILES:raise HTTPException(400,curation.PROFILE_HINT)
        try:count=max(1,min(12,int(body.get('count',4))));length=max(5,min(120,float(body.get('length',30))))
        except (TypeError,ValueError):raise HTTPException(400,'Choose a valid clip count and length.')
        if not (5<=length<=120):raise HTTPException(400,'Choose a valid clip length.')
        job=uuid.uuid4().hex;save(job,{'id':job,'status':'running','stage':'Starting local analysis','progress':0,'source':{'url':url}})
        def work():
            began=time.monotonic()
            try:
                if state.get(job,{}).get('cancel_requested'):
                    save(job,{'status':'canceled','stage':'Cancelled','message':'Download canceled before it started.','download_status':'canceled'});return
                source_id,p=download(url,job,body.get('source_height')) if url else (src.stem,src)
                if state.get(job,{}).get('cancel_requested'):return
                meta=probe(p)
                state[job].update(source_id=source_id,stage='Scanning movement and audio locally',progress=.3,message='Source ready; scanning locally.')
                def report(seconds):state[job].update(progress=min(.95,.3+.65*seconds/max(meta['duration'],1)),stage=f'Scanning movement + audio: {int(seconds)} / {int(meta["duration"])} seconds')
                clips,engine=smart.find(p,meta['duration'],count,length,lambda f,m:state[job].update(progress=f,stage=m),b_lang,DATA,float(body.get('min_len',length*.5)),True,None,mode in ('deep','strong'),curation.profile_weights(learn.load_weights(DATA),profile),True,profile)
                stage_status=smart.stage_engine.status_fields(clips)
                save(job,{'id':job,'status':'done','stage':'Candidates ready','progress':1,'source_id':source_id,'source':{'url':url},
                          'title':'Imported video' if url else 'Uploaded video','clips':clips,'engine':engine,**stage_status,
                          'elapsed_seconds':round(time.monotonic()-began,2),'meta':meta})
            except Exception as error:
                if state.get(job,{}).get('cancel_requested'):
                    save(job,{'id':job,'status':'canceled','stage':'Cancelled','message':'Download canceled; partial source preserved.','error':None,'download_status':'canceled'})
                else:save(job,{'id':job,'status':'error','error':str(error)[-700:]})
        threading.Thread(target=work,daemon=True).start();return {'job':job}

    @app.get('/analysis/{job}')
    def analysis_status(job:str):
        if job not in state:raise HTTPException(404,'Analysis unavailable after restart. Please retry.')
        return state[job]

    @app.get('/highlights')
    def highlights():return [dict(record,job=record['id']) for record in list(state.values()) if record.get('status')=='done' and record.get('clips')]

    @app.post('/highlight-source')
    def highlight_source(body:dict):
        record=state.get(str(body.get('job','')),{});id=record.get('source_id','');p=source_path(id)
        return {'id':id,**probe(p)}
