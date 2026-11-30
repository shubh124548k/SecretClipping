from pathlib import Path
from collections import OrderedDict
import copy, json, subprocess, uuid, threading, shutil
import sys
import time
import os
import storage    # first: validate writable storage and cache/temp paths
import compat    # then: PyAV 19 shim and a portable FFmpeg when none is installed
import ytdl      # then: keeps yt-dlp fresh before it is imported, and handles YouTube's bot check
import report    # local error log + "Report a problem"
import encoders  # picks NVENC / VideoToolbox / x264 by what works on this computer
import languages
import yt_dlp
from standalone import attach, source_height, source_format, quality_label
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, FileResponse
import uvicorn
import math
from layouts import CATALOG, CAM_FILLS, geometry, render_graph, text_positions, output_settings, valid_cam_fill
from captions import (transcribe, large_v3, write as write_captions, ANIMS, ascii_fold, collapse_repeats,
                      normalize_supplied_words, romanize_hindi_words, VALID_STYLES, DEFAULT_CAPTION_STYLE, STYLE_LABELS)
import styling
import brands
import hooks
import look_enhancement
import phase6_audio_enhancement
import curation
import facecam_detect
ROOT=storage.ROOT
DATA=storage.DATA;DATA.mkdir(parents=True,exist_ok=True)
print('SecretClipping storage:',storage.describe(),flush=True)
app=FastAPI()
state={}
import watchdog;watchdog.start(state,report.log_error)      # flags a job that has not moved for 15 minutes and logs where it waits
_PROBE_CACHE=OrderedDict()
_PROBE_CACHE_LIMIT=64
def _probe_signature(p):
 path=Path(p);st=path.stat()
 return (str(path.resolve()),st.st_size,st.st_mtime_ns,st.st_ctime_ns)
def _raw_probe(p):
 """Bounded, stat-keyed ffprobe cache: export and Make probe the same unchanged file many times."""
 key=_probe_signature(p)
 cached=_PROBE_CACHE.get(key)
 if cached is not None:
  _PROBE_CACHE.move_to_end(key)
  return copy.deepcopy(cached)
 j=json.loads(subprocess.run(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(p)],capture_output=True,text=True,check=True).stdout)
 _PROBE_CACHE[key]=j
 if len(_PROBE_CACHE)>_PROBE_CACHE_LIMIT:_PROBE_CACHE.popitem(last=False)
 return copy.deepcopy(j)
def probe(p):
 return _probe_meta(_raw_probe(p))
def _probe_meta(j):
 v=next(x for x in j['streams'] if x['codec_type']=='video')
 return {'w':v['width'],'h':v['height'],'duration':float(j['format']['duration'])}
def _probe_source_flags(j):
 fps,audio=30.0,False
 for s in j.get('streams',[]):
  if s.get('codec_type')=='video':
   try:
    a,b=s.get('r_frame_rate','30/1').split('/');fps=float(a)/float(b) if float(b) else 30.0
   except (ValueError,ZeroDivisionError):pass
  elif s.get('codec_type')=='audio':audio=True
 return min(max(fps,10.0),120.0),audio
def _cleanup_failed_export(job,partial=None):
 for path in ((partial,DATA/(job+'.mp4'),DATA/(job+'.ass'),DATA/(job+'.srt'),DATA/(job+'.vtt'),DATA/(job+'.json'),DATA/('.{0}.result.tmp'.format(job))) if partial is not None else (DATA/(job+'.mp4'),DATA/(job+'.ass'),DATA/(job+'.srt'),DATA/(job+'.vtt'),DATA/(job+'.json'),DATA/('.{0}.result.tmp'.format(job)))):
  if path is not None:path.unlink(missing_ok=True)
@app.get('/')
def home():return HTMLResponse((ROOT/'index.html').read_text(encoding='utf-8'),headers={'Cache-Control':'no-cache, no-store, must-revalidate'})
attach(app,DATA,state,probe)
@app.get('/layouts')
def native_layouts(top:float=.32,aspect:str='vertical',resolution:int=1080):
 try:
  width,height,_=output_settings({'aspect':aspect,'resolution':resolution})
  return [{'id':key,'name':name,'description':description,**geometry(key,top,width,height),**text_positions(key,top,width=width,height=height)} for key,name,description in CATALOG]
 except ValueError as e:raise HTTPException(400,str(e))

@app.post('/upload')
async def upload(file:UploadFile=File(...)):
 id=uuid.uuid4().hex;p=DATA/(id+'.mp4')
 with p.open('wb') as out:
  while b:=await file.read(4*1024*1024):out.write(b)
 try:m=probe(p)
 except Exception:
  p.unlink(missing_ok=True);raise HTTPException(400,'Choose a playable video file.')
 return {'id':id,**m,'source_handling':'working copy in validated storage; your original file was not moved or deleted',
         'working_copy':str(p),'original_videos':str(storage.ORIGINAL_VIDEOS)}
@app.get('/media/{id}')
def media(id:str):
 if not id.isalnum():raise HTTPException(404)
 p=DATA/(id+'.mp4')
 if not p.exists():raise HTTPException(404)
 return FileResponse(p,media_type='video/mp4')
@app.get('/assets/{name}')
def assets(name:str):
 if name not in ('app.js','style.css','extras.js','transcripts.js','vision.js','report.js'):raise HTTPException(404)
 return FileResponse(ROOT/name,headers={'Cache-Control':'no-cache, no-store, must-revalidate'})
def _folder_usage(path):
 total=0;count=0
 try:
  for item in Path(path).rglob('*'):
   if item.is_file():
    try:total+=item.stat().st_size;count+=1
    except OSError:pass
 except OSError:pass
 return {'bytes':total,'files':count}

@app.get('/storage')
def storage_info():
 paths=storage.describe();layout=storage.layout()
 return {'status':'validated_writable_storage','guard':{'install_root':str(storage.INSTALL_ROOT),'storage_root':str(storage.STORAGE_ROOT)},
         'paths':paths,'layout':layout,
         'usage':{name:_folder_usage(path) for name,path in {
          'original_videos':storage.ORIGINAL_VIDEOS,'processing':storage.PROCESSING,'projects':storage.PROJECTS,
          'exports':storage.EXPORTS,'my_clips':storage.MYCLIPS,'data':storage.DATA,
          'cache':storage.CACHE_ROOT,'logs':storage.LOG_ROOT}.items()}}

@app.get('/storage/config')
def storage_config_info():
 return {'current_storage_root':str(storage.STORAGE_ROOT),**storage.config_info()}

@app.post('/storage/config')
def storage_config_set(payload:dict):
 chosen=payload.get('storage_root') if isinstance(payload,dict) else None
 if not isinstance(chosen,str) or not chosen.strip():raise HTTPException(400,'Choose a storage folder.')
 try:
  config,root=storage.save_storage_root(chosen)
 except storage.StorageError as error:
  raise HTTPException(400,str(error))
 return {'ok':True,'config_path':str(config),'storage_root':str(root),'restart_required':True,
         'message':'Storage location saved. Restart SecretClipping to use it.'}

@app.post('/storage/config/reset')
def storage_config_reset():
 removed=storage.clear_storage_root()
 return {'ok':True,'removed':removed,'restart_required':True,
         'message':'Saved storage choice removed. Restart SecretClipping to use the default location.'}

@app.get('/storage/open/{kind}')
def storage_open(kind:str):
 choices={'downloads':storage.ORIGINAL_VIDEOS,'original_videos':storage.ORIGINAL_VIDEOS,
          'processing':storage.PROCESSING,'projects':storage.PROJECTS,'exports':storage.EXPORTS,
          'my_clips':storage.MYCLIPS,'data':storage.DATA,'cache':storage.CACHE_ROOT,
          'logs':storage.LOG_ROOT,'settings':storage.SETTINGS,'storage_root':storage.STORAGE_ROOT}
 target=choices.get(kind)
 if target is None:raise HTTPException(404,'Unknown storage folder.')
 if not target.is_dir():raise HTTPException(404,'Storage folder is not available.')
 try:os.startfile(str(target))
 except OSError as error:raise HTTPException(500,'Windows could not open that folder: '+str(error))
 return {'opened':kind,'path':str(target)}

@app.get('/text/{id}/{kind}')
def text_file(id:str,kind:str):
 if not id.isalnum() or kind not in ('srt','ass','vtt'):raise HTTPException(404)
 p=DATA/(id+'.'+kind)
 if not p.exists():raise HTTPException(404)
 return FileResponse(p,filename='neonclipping-'+id+'.'+kind)
@app.get('/library')
def library():
 records=[]
 groups=app.reedit_groups()
 for f in DATA.glob('*.json'):
  if f.name.endswith(('.state.json','.request.json','.words.json')):continue
  try:
   j=json.loads(f.read_text());result=j.get('result',{})
   if result.get('status')=='done' and not j.get('superseded_by') and (DATA/(f.stem+'.mp4')).exists():
    records.append({'id':f.stem,'title':j.get('settings',{}).get('title') or 'NeonClipping clip','created':f.stat().st_mtime,'meta':result.get('meta',{}),'settings':j.get('settings',{}),'srt':bool(result.get('srt')) and (DATA/(f.stem+'.srt')).exists(),**app.reedit_metadata(f.stem,j,groups)})
  except (ValueError,OSError):pass
 return sorted(records,key=lambda j:j['created'],reverse=True)

def source_range(b):
 id=str(b.get('id',''))
 if not id.isalnum() or not (DATA/(id+'.mp4')).exists():raise HTTPException(400,'Wait for source download, or upload a video.')
 src=DATA/(id+'.mp4');m=probe(src)
 try:start=float(b.get('start',0));end=float(b.get('end',min(30,m['duration'])))
 except (TypeError,ValueError):raise HTTPException(400,'Invalid time range.')
 if not all(map(math.isfinite,(start,end))) or not 0<=start<end<=m['duration']+.1:raise HTTPException(400,'Check start and end times.')
 if end-start>600:raise HTTPException(400,'Choose a clip shorter than 10 minutes.')
 return id,src,m,start,end

def use_auto_facecam(b):
  """Whether Make should search for the creator webcam.

  The original NeonClipping UI has one explicit switch for this ("Find it automatically when I press Make clips").
  A saved position or preset must not silently turn that switch off: it is the reason Make used a stale bottom-right
  box while the genuine webcam was in the top-right. Direct export and re-edit still use the drawn boxes as before.
  """
  return bool(b.get('cam_auto'))

def clip_cam_track(track,start,end,width,height):
 """Convert a detector track (normalized, source times) to clamped pixel boxes with clip-relative times.

 Detector samples are sparse (about once every eight minutes on a long stream), so points outside the clip are
 deliberately kept: they are the anchors the FFmpeg expression needs to interpolate the webcam position across
 the whole clip. Clamping the time to 0..duration here used to leave no points at all unless a sample happened to
 fall inside the clip, which silently disabled tracking and showed a stale facecam crop.
 """
 if not isinstance(track,(list,tuple)):return None
 points=[]
 for point in track:
  if not isinstance(point,dict):continue
  try:
   t=float(point['t'])-start
   x,y,w,h=(float(point[k]) for k in ('x','y','w','h'))
  except (KeyError,TypeError,ValueError):continue
  if not all(map(math.isfinite,(t,x,y,w,h))) or min(x,y)<0 or w<.01 or h<.01:continue
  px=max(0,min(width-2,int(x*width)));py=max(0,min(height-2,int(y*height)))
  pw=max(2,min(width-px,int(w*width)));ph=max(2,min(height-py,int(h*height)))
  points.append({'t':round(t,3),'x':px,'y':py,'w':pw,'h':ph})
 points.sort(key=lambda p:p['t'])
 return points or None

def gameplay_dark_bar_runs(frame, x, w):
 """Near-black rows at the top/bottom of a gameplay strip, in source pixels.

 A very low threshold is used so genuinely dark game scenes are not mistaken for baked-in letterbox bars.
 """
 try:import numpy as np
 except Exception:return 0,0
 x=max(0,int(x));w=max(0,int(w));strip=frame[:,x:x+w]
 if strip.size==0:return 0,0
 dark=(strip.max(axis=2)<=14).mean(axis=1)
 limit=max(2,round(strip.shape[0]*.25));top=bottom=0
 while top<limit and dark[top]>.9:top+=1
 while bottom<limit and dark[strip.shape[0]-1-bottom]>.9:bottom+=1
 return top,bottom

def trim_auto_gameplay_bars(path, meta, rect, start, end):
 """Trim source letterbox bars from the detector's full-height gameplay strip.

 Only an auto-detected full-height strip is considered; drawn boxes, the blur/fill/gameplay-only layouts and
 facecam tracking are untouched. A few frames are sampled across the clip so a single dark frame cannot trim it.
 """
 x,y,w,h=rect;sh=int(meta['h'])
 if y>max(2,round(sh*.005)) or abs(h-sh)>max(2,round(sh*.01)):return rect
 try:import cv2,numpy as np
 except Exception:return rect
 cap=cv2.VideoCapture(str(path))
 if not cap.isOpened():
  cap.release();return rect
 duration=max(0.0,float(end)-float(start));tops=[];bottoms=[]
 try:
  for offset in (.02,.25,.5,.75,.98):
   cap.set(cv2.CAP_PROP_POS_MSEC,(float(start)+duration*offset)*1000.0)
   ok,frame=cap.read()
   if not ok:continue
   top,bottom=gameplay_dark_bar_runs(frame,x,w)
   if top or bottom:tops.append(top);bottoms.append(bottom)
 finally:
  cap.release()
 if len(tops)<2:return rect
 top=int(np.median(tops));bottom=int(np.median(bottoms))
 if top<max(2,round(sh*.01)):top=0
 if bottom<max(2,round(sh*.01)):bottom=0
 if not top and not bottom:return rect
 # Two extra source pixels keep the scaler's edge ringing from reintroducing a visible dark seam.
 top=min(top+2,round(sh*.25));bottom=min(bottom+2,round(sh*.25))
 new_y=y+top;new_h=h-top-bottom
 if new_h<round(sh*.4):return rect
 return x,new_y,w,new_h

@app.post('/transcribe')
def caption_job(b:dict):
 id,src,m,start,end=source_range(b);job=uuid.uuid4().hex
 state[job]={'status':'running','message':'Starting local captions'}
 language=b.get('language') or None
 if not languages.valid(language):raise HTTPException(400,'Choose Auto, Hinglish or a language from the list.')
 def work():
  try:
   result=transcribe(src,start,end,DATA,lambda msg:state[job].update(message=msg),language)
   state[job]={'status':'done',**result,'source_id':id,'start':start,'end':end}
  except Exception as e:state[job]={'status':'error','error':'Caption generation failed: '+str(e)[-500:]}
 threading.Thread(target=work,daemon=True).start();return {'job':job}

@app.post('/export')
def export(b:dict):
 id,src,m,start,end=source_range(b)
 layout=b.get('layout','stack')
 if layout not in {x[0] for x in CATALOG}:raise HTTPException(400,'Choose a valid layout.')
 try:cam_fill=valid_cam_fill(b.get('cam_fill','cover') or 'cover')
 except (ValueError,TypeError) as e:raise HTTPException(400,str(e))
 style=b.get('caption_style',DEFAULT_CAPTION_STYLE)
 if style not in VALID_STYLES:raise HTTPException(400,'Choose a valid caption style.')
 if (b.get('caption_anim') or 'highlight') not in ANIMS:raise HTTPException(400,'Choose a valid caption animation.')
 # A preset or a re-opened clip can carry a stale box. When auto facecam is on, the export must find the creator
 # again rather than render the remembered corner; the explicit checkbox stays authoritative on this path too.
 if use_auto_facecam(b) and not b.get('cam_track'):
  try:
   fc=facecam_detect.detect(src)
   if fc.get('found'):
    b={**b,'cam':fc['cam'],'game':fc['game'],'cam_track':fc.get('cam_track')}
  except Exception:pass
 try:
  top=float(b.get('top',.32));position=int(b.get('caption_y',1450))
  if not math.isfinite(top) or not .2<=top<=.5 or not 400<=position<=1750:raise ValueError()
  rects=[]
  for key in ['cam','game']:
   r=b[key];values=[float(r[k]) for k in ('x','y','w','h')]
   if not all(map(math.isfinite,values)) or min(values)<0 or values[2]<.01 or values[3]<.01:raise ValueError()
   x=max(0,min(m['w']-2,int(values[0]*m['w'])));y=max(0,min(m['h']-2,int(values[1]*m['h'])))
   w=max(2,min(m['w']-x,int(values[2]*m['w'])));h=max(2,min(m['h']-y,int(values[3]*m['h'])))
   rects.append((x,y,w,h))
 except (KeyError,ValueError,TypeError,OverflowError):raise HTTPException(400,'Check crop regions, face height and caption position.')
 if layout not in ('blur','fill','game'):
  rects[1]=trim_auto_gameplay_bars(src,m,rects[1],start,end)
 try:width,height,fps=output_settings(b)
 except (ValueError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 if b.get('captions') and 'words' in b:
  try:b={**b,'words':subtitles.validate_words(normalize_supplied_words(b['words'],b.get('language') or None),end-start)}
  except (ValueError,KeyError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 import camfx
 try:look_chain,look_evidence=look_enhancement.video(b)
 except (ValueError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 try:phase6_audio_enhancement.settings(b)   # validate synchronously before the job exists
 except (ValueError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 try:cam_fx=camfx.filter(b)
 except (ValueError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 track=clip_cam_track(b.get('cam_track'),start,end,m['w'],m['h'])
 graph=render_graph(layout,rects,top,width,height,cam_fx,track,(m['w'],m['h']),cam_fill=cam_fill)
 try:brands.appearance(b)
 except (ValueError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 try:hooks.settings(b)
 except (ValueError,TypeError,OverflowError) as e:raise HTTPException(400,str(e))
 try:plan=styling.plan(b,DATA)
 except ValueError as e:raise HTTPException(400,str(e))
 job=uuid.uuid4().hex;out=DATA/(job+'.mp4');partial=DATA/('.{0}.partial.mp4'.format(job));state[job]={'status':'running','message':'Preparing export'}
 def work():
  try:
   # Probe inside the worker: export() must stay free of subprocess calls so
   # synchronous style validation remains testable and non-blocking.
   try:
    source_flags=_probe_source_flags(_raw_probe(src))
   except Exception:
    source_flags=(30.0,True)
   has_audio=source_flags[1]
   if plan:plan.source_flags=source_flags
   words=[]
   if b.get('captions',False):
    if isinstance(b.get('words'),list):
     for word in b['words']:
      a=float(word['start']);z=float(word['end']);text=str(word['text'])[:100]
      if math.isfinite(a) and math.isfinite(z) and 0<=a<z<=end-start+.1:words.append({'start':a,'end':z,'text':text})
    else:words=transcribe(src,start,end,DATA,lambda msg:state[job].update(message=msg),b.get('language') or None)['words']
   dur=end-start;g2=graph
   if plan:plan.data=DATA;plan.job=job;g2=plan.graph(graph,src,width,height,dur)
   base_label='[base]'
   if look_chain:
    g2+=f';[base]{look_chain}[look]';base_label='[look]'
   placement=text_positions(layout,top,position,width,height);hook_y=placement['hook_y'];caption_pos=placement['caption_y'];hook_text=str(b.get('hook',''))
   if plan and plan.template!='none':caption_pos=plan.template_caption_y;hook_text=''
   ass,srt=write_captions(words,style,DATA,job,hook_text,caption_pos,hook_y,width,height,b.get('caption_anim') or 'highlight',b)
   if words:
    (DATA/(job+'.vtt')).write_text(subtitles.write_track(subtitles.parse_track((DATA/srt).read_text(encoding='utf-8'),allow_overlap=True),'vtt',allow_overlap=True),encoding='utf-8')
   if plan:styling.append_ass(DATA/ass,plan,dur)
   fc_core=g2+f';{base_label}ass={ass}[v]'
   # Measured audio enhancement, with a conservative fallback to original audio
   # if a filter is unsupported by the bundled FFmpeg on this computer.
   try:audio_result=phase6_audio_enhancement.plan(b,src,start,end,has_audio)
   except Exception as e:audio_result={'filter':None,'evidence':{'enabled':False,'skip_reason':'Audio analysis failed: '+str(e)[:200]}}
   voice_fx=audio_result['filter'];audio_evidence=audio_result['evidence']
   fade_video=hooks.fade_on(b) and dur>1.2
   if fade_video:
    fc_core+=f';[v]fade=t=in:st=0:d=0.25,fade=t=out:st={max(0,dur-0.3):.2f}:d=0.3[vfade]';vmap='[vfade]'
   else:vmap='[v]'
   fade_audio=f'afade=t=in:st=0:d=0.25,afade=t=out:st={max(0,dur-0.3):.2f}:d=0.3' if fade_video else None
   # Post-mix protection for voice plus any uploaded music bed. The voice chain
   # already contains its own limiter; styling uses this only when music exists.
   tail_audio=','.join(part for part in (fade_audio,'alimiter=limit=0.95:attack=5:release=50:level=false') if part)
   state[job].update(message='Rendering vertical clip with '+STYLE_LABELS.get(style,style)+' captions' if words else 'Rendering vertical clip')
   def render_attempt(enhance):
    fx=voice_fx if enhance else None
    af,amap=plan.audio(dur,fx,tail_audio) if plan else (None,None)
    local_fc=fc_core+(f';{af}' if af else '')
    audio_filter=None
    if not af and has_audio and (fx or fade_audio):
     audio_filter=','.join(part for part in (fx,fade_audio) if part)
    cmd=['ffmpeg','-y','-v','error','-ss',str(start),'-t',str(end-start),'-i',str(src),*(plan.inputs if plan else []),'-filter_complex',local_fc,'-map',vmap,'-map',amap or '0:a?',*(['-af',audio_filter] if audio_filter else []),'-t',str(dur),'-c:a','aac','-b:a','160k','-movflags','+faststart']
    if fps:cmd+=['-r',str(fps),'-fps_mode','cfr']
    for encoder in encoders.h264(cq=20,x264_preset='fast',nv_preset='p5'):
     # NVIDIA: also decode the source on the GPU (4K VP9/AV1 on the CPU is what pinned it at 100%); retry on the CPU if that fails.
     for hw in ((['-hwaccel','auto'],[]) if encoder[1]!='libx264' and encoder[1]!='h264_videotoolbox' else ([],)):
      partial.unlink(missing_ok=True)
      r=subprocess.run(cmd[:4]+hw+cmd[4:]+encoder+['-pix_fmt','yuv420p',str(partial)],capture_output=True,text=True,cwd=str(DATA))
      if r.returncode==0:break
     if r.returncode==0:break
    return r,encoder,local_fc,audio_filter
   audio_fallback=None
   if voice_fx:
    r,encoder,final_fc,final_af=render_attempt(True)
    if r.returncode:
     audio_fallback=(r.stderr or '')[-900:]
     state[job].update(message='Audio enhancement unavailable; retrying with original audio')
     r,encoder,final_fc,final_af=render_attempt(False)
   else:r,encoder,final_fc,final_af=render_attempt(False)
   if r.returncode:raise RuntimeError(r.stderr[-900:])
   # A zero exit code plus a successful probe is not proof of a playable file.
   # Decode every frame before reporting success.
   if not partial.is_file() or partial.stat().st_size<1024:raise RuntimeError('Render produced no usable output file.')
   decode=subprocess.run(['ffmpeg','-v','error','-i',str(partial),'-f','null','-'],capture_output=True,text=True,timeout=max(120,int(dur*4)))
   if decode.returncode:raise RuntimeError('Output failed full decode validation: '+(decode.stderr or '')[-900:])
   audio_applied=bool(voice_fx) and not audio_fallback
   raw_output_probe=_raw_probe(partial)
   try:output_audio=phase6_audio_enhancement.output_measure(partial,probe_json=raw_output_probe)
   except Exception as e:output_audio={'has_audio':False,'error':'measurement failed: '+str(e)[:200]}
   finished={'status':'done','file':job,'meta':_probe_meta(raw_output_probe),'encoder':encoder[1],'caption_words':len(words),
             'srt':f'/text/{job}/srt' if words else None,'decode_validated':True,
             'look':look_evidence,'filter_complex':final_fc,
             'audio_enhancement':{'applied':audio_applied,'filter':(voice_fx if audio_applied else None),
                                  'fallback_reason':audio_fallback,'source_audio_preserved':True,
                                  'phase6':audio_evidence,'output':output_audio},
             'audio_filter':final_af}
   partial.replace(out)
   export_path=storage.EXPORTS/(job+'.mp4')
   export_mode=storage.publish_file(out,export_path)
   finished['export_path']=str(export_path)
   finished['export_publish_mode']=export_mode
   result_temp=DATA/('.{0}.result.tmp'.format(job))
   with result_temp.open('w',encoding='utf-8') as handle:
    handle.write(json.dumps({'source':id,'settings':{**b,'words':words},'result':finished},indent=2));handle.flush();os.fsync(handle.fileno())
   result_temp.replace(DATA/(job+'.json'))
   state[job]=finished
  except Exception as e:
   _cleanup_failed_export(job,partial)
   state[job]={'status':'error','error':str(e)}
 threading.Thread(target=work,daemon=True).start();return {'job':job}
try:LIVE_AUTO_HOURS=max(.25,float(os.environ.get('NEONCLIPPING_LIVE_AUTO_HOURS','3')))   # unattended creator-watch sessions stop after this many hours
except ValueError:LIVE_AUTO_HOURS=3.0
PAD=4.0         # seconds fetched before a section: yt-dlp cuts on a keyframe, export trims exactly
FAST_OVER=600   # seconds: longer videos go audio-first, short ones are downloaded whole
ANALYSIS_MODES=('fast','deep','strong')
def _yt(opts):
 return ytdl.YDL({'noplaylist':True,'quiet':True,'no_warnings':True,'socket_timeout':20,'retries':3,'fragment_retries':3,'concurrent_fragment_downloads':6,**opts})
def _dur(p):
 r=subprocess.run(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',str(p)],capture_output=True,text=True,check=True);return float(r.stdout.strip())

def _pcm(path,start=None,length=None):
 import numpy as np
 cmd=['ffmpeg','-v','error']+(['-ss',f'{max(0,start):.2f}'] if start is not None else [])+(['-t',f'{length:.2f}'] if length else [])+['-i',str(path),'-vn','-ac','1','-ar','8000','-f','s16le','pipe:1']
 return np.frombuffer(subprocess.run(cmd,capture_output=True).stdout,dtype=np.int16).astype('float32')
def section_start(audio_file,section_file,expected):
 """Where the downloaded section really begins in the source (it is cut on a keyframe), found by matching its sound to the audio track."""
 import numpy as np
 needle=_pcm(section_file,0,25)
 if len(needle)<8000*5 or float(np.abs(needle).mean())<20:return expected
 a0=max(0,expected-20);hay=_pcm(audio_file,a0,20+20+len(needle)/8000+2)
 if len(hay)<len(needle):return expected
 size=1<<(len(hay)+len(needle)).bit_length()
 corr=np.fft.irfft(np.fft.rfft(hay,size)*np.conj(np.fft.rfft(needle,size)),size)[:len(hay)-len(needle)+1]
 return a0+int(np.argmax(corr))/8000

def axes(f):
 """Four readable 0-100 axes from the scoring features (None = not measured for this clip)."""
 def mean(keys):
  v=[f[k] for k in keys if f.get(k) is not None]
  return round(100*sum(v)/len(v)) if v else None
 return {'energy':mean(('loud','shout')),'action':mean(('motion','flash','strobe')),'words':mean(('words',)),'ai':mean(('llm',)),'chat':mean(('chat',))}

def ai_found(moments,yt_words,duration):
 """Candidates built from moments the user pasted from a chatbot (see aiparts.py) instead of the local finder."""
 import captions_yt
 out=[]
 for m in moments:
  try:s=float(m['start']);e=float(m['end'])
  except (KeyError,TypeError,ValueError):continue
  if not(math.isfinite(s) and math.isfinite(e)) or not 0<=s<e or s>=duration or e-s>180:continue
  e=min(e,duration);w=captions_yt.window(yt_words,s,e) if yt_words else None
  out.append({'start':s,'end':e,'score':50,'rank':.5,'title':str(m.get('title') or '')[:90],'hook':str(m.get('hook') or '')[:90],'words':w or None,'features':{'llm':.85},'reason':'Picked from your AI answer','language':None})
 if not out:raise RuntimeError('None of the pasted moments fit inside this video.')
 return out,'AI answer'

@app.post('/make')
def make(b:dict):
 """One click. Short video: download, smart highlights, export. Long video (PeakCut-style): download AUDIO only, pick moments from
 audio + transcript, then fetch just those video sections. Clips stream into state[job]['clips']."""
 url,src0=app.neon['new_source'](b);save=app.neon['save']
 try:
  count=max(1,min(12,int(b.get('count',4))));raw_max=float(b.get('max_len',b.get('length',60)));raw_min=float(b.get('min_len',30))
  if not (math.isfinite(raw_max) and math.isfinite(raw_min)):raise ValueError()
  max_len=max(10,min(180,raw_max));min_len=max(5,min(max_len,raw_min))
 except (TypeError,ValueError,OverflowError):raise HTTPException(400,'Choose a valid clip count and length range.')
 if raw_min>raw_max:raise HTTPException(400,'Minimum clip length is longer than the maximum. Make the minimum smaller or the maximum bigger.')
 moments=b.get('moments')
 if moments is not None:
  if not isinstance(moments,list) or not 1<=len(moments)<=40 or not all(isinstance(m,dict) for m in moments):raise HTTPException(400,'Moments must be a list of 1 to 40 items with start and end.')
  count=min(24,len(moments))
 mode=b.get('mode','strong')
 if mode not in ANALYSIS_MODES:raise HTTPException(400,'Choose Fast, Deep or Strong analysis mode.')
 src_h=source_height(b.get('source_height'))     # how sharp the downloaded source is: 1080p by default, 4K or 720p on request
 profile=b.get('moment_profile',curation.DEFAULT_PROFILE)
 if profile not in curation.PROFILES:raise HTTPException(400,curation.PROFILE_HINT)
 try:focus_brief,include_phrases,exclude_phrases=curation.focus_settings(b)
 except ValueError as error:raise HTTPException(400,str(error))
 acc='best' if b.get('accurate')=='best' else 'fast'     # the turbo/"accurate" local model was removed: its captions were worse than YouTube's. Only Best Hindi (large-v3) uses a local model on purpose.
 layout=b.get('layout','blur');style=b.get('caption_style',DEFAULT_CAPTION_STYLE);language=b.get('language') or None
 if layout not in {x[0] for x in CATALOG}:raise HTTPException(400,'Choose a valid layout.')
 try:cam_fill=valid_cam_fill(b.get('cam_fill','cover') or 'cover')
 except (ValueError,TypeError) as e:raise HTTPException(400,str(e))
 if not languages.valid(language):raise HTTPException(400,'Choose Auto, Hinglish or a language from the list.')
 from translit import to_hinglish
 top_h=b.get('top');cam=b.get('cam') or {'x':0,'y':0,'w':.25,'h':.3};game=b.get('game') or {'x':.25,'y':0,'w':.75,'h':1}
 job=uuid.uuid4().hex;save(job,{'id':job,'status':'running','stage':'Starting','progress':0,'clips':[],'source':{'url':url}})
 def work():
  began=time.monotonic()
  try:
   import stage_engine
   from smart import find
   fast=False;title='';yt_words=None;video_lang=''
   if url:
    save(job,{'stage':'Reading video info','progress':.01})
    with _yt({'skip_download':True}) as y:info=y.extract_info(url,download=False)
    if info.get('is_live') or info.get('live_status') in ('is_live','is_upcoming'):
     raise RuntimeError('This stream is live right now. Use the Live clipping panel to clip it while it is on, or wait until it ends and use Make clips on the finished video.')
    video_lang=str(info.get('language') or '')
    fast=float(info.get('duration') or 0)>FAST_OVER and not info.get('is_live') and mode=='fast';title=info.get('title') or ''
    try:
     from captions_yt import from_info
     yt_words=from_info(info,language);save(job,{'transcript_source':'YouTube captions' if yt_words else 'speech model'})
    except Exception:yt_words=None
   if not url and src0:
    try:
     import transcripts
     yt_words=transcripts.cached_source(DATA,src0,language)
     if yt_words:save(job,{'transcript_source':'Saved full-source transcript'})
    except (OSError,ValueError):pass
   # Discovery cues are script-sensitive. Romanise a copy for Auto/Hinglish so
   # Devanagari YouTube words can match the same cues as spoken Roman Hinglish;
   # the exported captions keep the original words and their timestamps.
   discovery_words=normalize_supplied_words(yt_words,language) if yt_words else None
   save(job,{'fast_path':fast,'title':title})
   import learn, action
   import vision
   from concurrent.futures import ThreadPoolExecutor as _TP
   W=curation.profile_weights(learn.load_weights(DATA),profile)
   def lowres_section(u,c):
    """A tiny 144p copy of just this candidate, only for looking at the action (motion, flashes, light strobes)."""
    from yt_dlp.utils import download_range_func
    name='lr_'+uuid.uuid4().hex
    with _yt({'format':'worst[ext=mp4]/bv*[height<=240][ext=mp4]/worst','outtmpl':str(DATA/(name+'.%(ext)s')),'merge_output_format':'mp4',
              'download_ranges':download_range_func(None,[(max(0,c['start']),c['end'])])}) as y:y.download([u])
    f=next(x for x in DATA.glob(name+'.*') if x.suffix not in ('.part','.ytdl'))
    return f,0.0
   def choose(pool_clips,locate):
    """Look at the action in the best candidates, re-rank with the learned weights, keep `count`."""
    K=min(len(pool_clips),count*2)
    top=pool_clips[:K];save(job,{'stage':'Checking action in the best moments','progress':.5})
    def one(c):
     tmp=None
     try:
      f,off=locate(c)
      tmp=f if str(f).startswith(str(DATA)) and Path(f).name.startswith('lr_') else None
      c['_act']=action.analyze(f,off,c['end']-c['start'])
      if b.get('vision_review'):
       try:c['visual_review']=vision.review(f,off,c['end']-c['start'],DATA,lambda message:save(job,{'stage':message}))
       except Exception as error:c['visual_error']=str(error)[-160:]
     except Exception as e:c['_act']=None;c['reason']=c.get('reason','')+' (no action check)'
     finally:
      if tmp:Path(tmp).unlink(missing_ok=True)
    with _TP(max_workers=4) as ex:list(ex.map(one,top))
    for key in ('motion','flash','strobe','cuts'):
     vals=[c['_act'][key] for c in top if c.get('_act')]
     if not vals:continue
     lo,hi=min(vals),max(vals)
     for c in top:
      if c.get('_act'):
       v=c['_act'][key];c['features'][key]=round(.5*v+.5*((v-lo)/(hi-lo) if hi>lo else v),3)
    for c in top:
     if c.get('visual_review'):
      try:
       import smart
       observations='\n'.join(frame['description'] for frame in c['visual_review']['frames'])
       judged=smart._judge(c['visual_review']['model'],(c.get('transcript') or '[No speech]')+'\n[Sampled visual observations; uncertain, do not infer unseen events]\n'+observations,focus_brief)
       old=c['features'].get('llm');c['features']['llm']=judged['score']/10 if old is None else .7*old+.3*judged['score']/10
       if focus_brief:c['focus_match']=judged['focus_match']
      except Exception as error:c['visual_error']=str(error)[-160:]
     c['rank']=curation.focus_rank(learn.score(c['features'],W),c.get('focus_match'));c['score']=round(c['rank']*100)
     cues=[n for n,k,t in (('shouting','shout',.6),('loud jump','loud',.6),('exclamations','words',.5),('fast motion','motion',.7),('explosion/flash','flash',.5),('police-light flicker','strobe',.5)) if (c['features'].get(k) or 0)>=t]
     c['reason']=(('Cues: '+', '.join(cues)) if cues else 'Steady energy')+(f" · AI {c['llm']:g}/10" if c.get('llm') else '')
     if c.get('visual_review'):c['reason']+=' · 3 visual frames reviewed'
     elif c.get('visual_error'):c['reason']+=' · visual review unavailable; using transcript/activity'
     c.pop('_act',None)
    top.sort(key=lambda c:-c['rank'])
    return top[:count] if moments else curation.select(top,count,profile)
   sections=None
   if fast:
    def hook(d):
     t=d.get('total_bytes') or d.get('total_bytes_estimate')
     if t and d.get('status')=='downloading':save(job,{'stage':f"Downloading audio {d['downloaded_bytes']/1048576:.0f}/{t/1048576:.0f} MB",'progress':.02+.1*d['downloaded_bytes']/t})
    with _yt({'format':'ba[ext=m4a]/ba/worst','outtmpl':str(DATA/(job+'.audio.%(ext)s')),'progress_hooks':[hook]}) as y:y.download([url])
    p=next(f for f in DATA.glob(job+'.audio.*') if f.suffix not in ('.part','.ytdl'));duration=_dur(p);sid=job
    save(job,{'meta':{'duration':duration},'stage':'Finding moments in audio','progress':.12})
    beat={'live':True,'seen':time.monotonic()}
    def scan_report(f,m):beat['seen']=time.monotonic();save(job,{'stage':m,'progress':.12+.4*f})
    def heartbeat():
     t0=time.monotonic()
     while beat['live']:
      time.sleep(4)
      if beat['live'] and time.monotonic()-beat['seen']>=4:save(job,{'stage':f'Finding moments in audio · working {int(time.monotonic()-t0)}s (long videos take a few minutes)'})
    threading.Thread(target=heartbeat,daemon=True).start()
    try:found,engine=ai_found(moments,discovery_words,duration) if moments else find(p,duration,count,max_len,scan_report,language,DATA,min_len,False,discovery_words,False,W,False,profile,focus_brief,include_phrases,exclude_phrases)
    finally:beat['live']=False
    stage_status=stage_engine.status_fields(found)
    found=choose(found,lambda c:lowres_section(url,c))
    if not found:
     save(job,{'status':'done','stage':'No moments matched the transcript filters. Broaden the focus or required phrases.','progress':1,'clips':[],'elapsed_seconds':round(time.monotonic()-began,2),**stage_status});return
    save(job,{'engine':engine+' (audio-first)','stage':'Fetching only the chosen sections','progress':.58,'candidates':len(found),**stage_status})
    from concurrent.futures import ThreadPoolExecutor
    from yt_dlp.utils import download_range_func
    def section(i,c):
     name=uuid.uuid4().hex
     for attempt in range(3):     # an FFmpeg crash on one section (seen on some FFmpeg 9.1 builds) must not lose the whole video
      try:
       with _yt({'format':source_format(src_h),'merge_output_format':'mp4','outtmpl':str(DATA/(name+'.%(ext)s')),
                 'download_ranges':download_range_func(None,[(max(0,c['start']-PAD),c['end']+1)])}) as y:y.download([url])
       return name
      except Exception:
       if attempt==2:raise
       time.sleep(3*(attempt+1))
    pool=ThreadPoolExecutor(max_workers=3);sections=[pool.submit(section,i,c) for i,c in enumerate(found)]
   else:
    if url:
     save(job,{'stage':'Downloading source ('+quality_label(src_h)+')','progress':.02});sid,p=app.neon['download'](url,job,src_h)
    else:sid,p=src0.stem,src0
    if state.get(job,{}).get('cancel_requested'):return
    meta=probe(p);duration=meta['duration'];save(job,{'source_id':sid,'meta':meta,'stage':'Finding moments','progress':.32,
                                                        'message':'Source downloaded and validated; scanning locally.'})
    found,engine=ai_found(moments,discovery_words,duration) if moments else find(p,duration,count,max_len,lambda f,m:save(job,{'stage':m,'progress':.32+.34*f}),language,DATA,min_len,True,discovery_words,mode in ('deep','strong'),W,False,profile,focus_brief,include_phrases,exclude_phrases)
    stage_status=stage_engine.status_fields(found)
    found=choose(found,lambda c:(p,c['start']))
    if not found:
     save(job,{'status':'done','stage':'No moments matched the transcript filters. Broaden the focus or required phrases.','progress':1,'clips':[],'elapsed_seconds':round(time.monotonic()-began,2),**stage_status});return
    save(job,{'engine':engine,'stage':'Rendering clips','progress':.6,'candidates':len(found),**stage_status})
   done=[];detected={}
   auto_cam=use_auto_facecam(b)
   if not auto_cam:save(job,{'facecam':{'found':False,'confidence':0.0,'manual':True,'reason':'Automatic facecam search is off; your selected boxes were used.'}})
   uploader=str((info.get('channel') or info.get('uploader') or '')) if url else ''
   for i,c in enumerate(found):
    if not moments and c.get('transcript') and b.get('hook_enabled') is not False:
     try:
      import smart
      model=smart._model(profile!='action' or mode in ('deep','strong'))
      if model:
       save(job,{'stage':f'Writing opening heading {i+1}/{len(found)}'})
       c['hook']=smart._heading(model,c['transcript'])
     except Exception:pass
    if sections:
     sid2=sections[i].result();real=section_start(p,DATA/(sid2+'.mp4'),max(0,c['start']-PAD));start=max(0,c['start']-real);end=min(_dur(DATA/(sid2+'.mp4')),start+c['end']-c['start']);words=c.get('words')
    else:sid2=sid;start=c['start'];end=c['end'];words=c.get('words')
    cam_use,game_use,cam_track_use=cam,game,None
    if auto_cam:
     # Audio-first Make downloads one section per clip: detect on each section, not just the first one, so a webcam that
     # moves or changes size between sections is followed from its own frames. Full-source jobs reuse the one result.
     section=DATA/(sid2+'.mp4');key=str(section)
     try:
      if key not in detected:detected[key]=facecam_detect.detect(section)
      fc=detected[key]
      save(job,{'facecam':{**{k:fc.get(k) for k in ('found','confidence','method','cam','game','face_rate','face_score','face_drift','face_size_jitter','inside_motion','border','calm','game_motion','reason','limitation')},'cam_track_points':len(fc.get('cam_track') or [])}})
      if fc.get('found'):
       cam_use,game_use=fc['cam'],fc['game']
       cam_track_use=fc.get('cam_track')
     except Exception as e:save(job,{'facecam':{'found':False,'reason':'detection failed: '+str(e)[:80]}})
    lang=language or ('hinglish' if (video_lang.startswith('hi') or c.get('language')=='hi') else None)
    body={'id':sid2,'start':start,'end':end,'layout':layout,'cam_fill':cam_fill,'top':(top_h if isinstance(top_h,(int,float)) and .2<=top_h<=.5 else .32),'captions':True,'caption_style':style,'language':lang,'hook':'','suggested_hook':(' '.join(to_hinglish(w) for w in c.get('hook','').split()) if lang=='hinglish' else c.get('hook','')),
          'aspect':b.get('aspect','vertical'),'resolution':b.get('resolution',1080),'fps':b.get('fps',0),'title':c.get('title',''),'post_caption':c.get('title',''),'batch_id':job,'source_url':url,'cam':cam_use,'game':game_use,'cam_track':cam_track_use,'features':c.get('features'),'weights_used':W,'moment_profile':profile,'focus_brief':focus_brief,'focus_match':c.get('focus_match'),'visual_review':c.get('visual_review')}
    for k in styling.KEYS+brands.KEYS+hooks.KEYS:
     if b.get(k) not in (None,''):body[k]=b[k]
    if b.get('credit_auto') and uploader and not body.get('credit'):body['credit']='Clip: '+uploader[:40]
    trusted_words=c.get('word_source') in ('yt','saved') or c.get('language')=='yt'
    if acc!='fast' or not trusted_words:
     # Local ASR only when requested or no trusted YouTube/full-source words exist.
     # base/small scout words rank moments; they are not promoted to final captions.
     save(job,{'stage':f'Accurate captions {i+1}/{len(found)}'})
     body['words']=transcribe(DATA/(sid2+'.mp4'),start,end,DATA,lambda m:None,lang,(large_v3() if acc=='best' else None))['words']
     caption_source='Local speech recognition'
    else:
     ws=c['words']       # YouTube's own captions: better than a local model on game audio, and no waiting
     if lang=='hinglish':
      ws=collapse_repeats(romanize_hindi_words(ws))
      ws=[w for w in ws if str(w.get('text','')).strip()]
     body['words']=ws
     caption_source='YouTube captions' if url else 'Saved full-source transcript'
    save(job,{'caption_source':caption_source})
    ej=export(body)['job']
    while state.get(ej,{}).get('status')=='running':time.sleep(.7)
    r=state[ej]
    done.append({'viral':min(99,c['score']),'axes':axes(c.get('features') or {}),'file':ej,'start':c['start'],'end':c['end'],'title':c.get('title') or 'Clip %d'%(i+1),'hook':c.get('hook',''),'score':c['score'],'reason':c.get('reason',''),
                 'error':r.get('error'),'srt':r.get('srt'),'visual_review':c.get('visual_review')})
    save(job,{'clips':list(done),'stage':f'Rendered {i+1}/{len(found)}','progress':.6+.4*(i+1)/len(found)})
   save(job,{'status':'done','stage':'Clips ready','progress':1,'message':'Clips are ready in My clips and Exports.',
             'error':None,'elapsed_seconds':round(time.monotonic()-began,1)})
  except Exception as e:
   if state.get(job,{}).get('cancel_requested'):
    save(job,{'status':'canceled','stage':'Cancelled','message':'Download canceled; partial source preserved.','error':None,'download_status':'canceled'})
   else:save(job,{'status':'error','stage':'Import failed','message':str(e)[-600:],'error':str(e)[-600:],'download_status':'error'})
 threading.Thread(target=work,daemon=True).start();return {'job':job}
LIVE={}

def live_render(sess,start,dur,why,chat_feature):
 """Cut the backdated window out of the growing recording, caption it, write a hook, export with the user's layout."""
 import learn,excite
 from translit import to_hinglish
 o=sess.opts;name=uuid.uuid4().hex;out=DATA/(name+'.mp4');T={};_t=time.time()
 def lap(k):
  nonlocal _t;T[k]=round(time.time()-_t,1);_t=time.time()
 for enc in encoders.h264(cq=21,x264_preset='veryfast',nv_preset='p4'):
  r=subprocess.run(['ffmpeg','-y','-v','error','-ss',f'{start:.2f}','-i',str(sess.rec),'-t',f'{dur:.2f}',*enc,'-c:a','aac','-b:a','160k',str(out)],capture_output=True,text=True)
  if r.returncode==0 and out.exists() and out.stat().st_size>10000:break
 else:raise RuntimeError('Could not cut the clip from the recording: '+r.stderr[-150:])
 real=_dur(out);lap('cut')
 lang=o.get('language') or None;want_caps=o.get('captions',True) is not False
 if want_caps:
  res=transcribe(out,0,real,DATA,lambda m:None,lang,None)   # no hard-coded 'base'; use the same quality gate as manual captions
  words=res['words']
  if res.get('language')=='hi' and lang in (None,'hinglish'):
   words=romanize_hindi_words(words)
 else:words=[]
 text=' '.join(w['text'] for w in words);lap('captions')
 title,hook,llm='Live clip','',None
 try:
  import smart
  m=smart._model()
  if m and len(text.split())>=4:
   sc,t,h=smart._ask(m,text);title,hook,llm=t or title,h,sc/10
 except Exception:pass
 loud=None
 try:
  import numpy as np
  from highlights import _audio
  rms,hf=_audio(out)
  if len(rms)>4:
   base=float(np.median(rms))+1e-4;loud=float(min(1.0,max(0.0,(float(np.percentile(rms,95))/base-1.0)/3.0)))
 except Exception:pass
 hm=o.get('hook_mode','ai');stream_title=str(sess.state.get('title') or '')
 if hm=='title' and stream_title:hook=stream_title[:70]
 elif hm=='custom' and o.get('hook_text'):hook=str(o['hook_text'])[:70]
 feats={'chat':chat_feature,'words':excite.window_score(words,real),'llm':llm,'loud':loud}
 W=learn.load_weights(DATA);viral=min(99,round(100*learn.score(feats,W)))
 body={'id':name,'start':0,'end':real,'layout':o.get('layout','blur'),'cam_fill':o.get('cam_fill') if o.get('cam_fill') in CAM_FILLS else 'cover','captions':want_caps,'caption_style':o.get('caption_style',DEFAULT_CAPTION_STYLE),'hook':hook,
       'aspect':o.get('aspect','vertical'),'resolution':o.get('resolution',1080),'fps':o.get('fps',0),'title':title,'post_caption':title,'cam':o['cam'],'game':o['game'],'top':o.get('top',.32),'words':words,'features':feats,'weights_used':W,'creator':o.get('creator')}
 for k in styling.KEYS+brands.KEYS+hooks.KEYS:
  if o.get(k) not in (None,''):body[k]=o[k]
  # Automatic clips must not inherit the style panel's checked hook box or lose their resolved language.
  body['language']=lang;body['hook_enabled']=False
 lap('score')
 ej=export(body)['job']
 while state.get(ej,{}).get('status')=='running':time.sleep(.3)
 r=state[ej]
 if r.get('error'):raise RuntimeError(r['error'])
 lap('render')
 return {'secs':T,'file':ej,'title':title,'hook':hook,'why':why,'viral':viral,'axes':axes(feats),'at':int(sess.now()),'reason':why,'start':round(start),'end':round(start+real)}

def start_live(target,opts,creator=None,before=24,after=14):
 """Start one live-clipping session (used by the Live panel and by the creator watcher). Only one runs at a time."""
 import live_session
 for s_ in LIVE.values():
  if s_.state['status'] in ('starting','recording'):raise RuntimeError('A live session is already running. Stop it first.')
 sess=live_session.LiveSession(target,DATA,live_render,before,after)
 sess.creator=creator;sess.auto=bool(creator);sess.max_seconds=LIVE_AUTO_HOURS*3600 if creator else None
 sess.opts={'layout':opts.get('layout','blur'),'cam_fill':opts.get('cam_fill') if opts.get('cam_fill') in CAM_FILLS else 'cover','caption_style':opts.get('caption_style',DEFAULT_CAPTION_STYLE),'language':opts.get('language') or None,
            'cam':opts.get('cam') or {'x':0,'y':0,'w':.25,'h':.3},'game':opts.get('game') or {'x':.25,'y':0,'w':.75,'h':1},
            'aspect':opts.get('aspect','vertical'),'resolution':opts.get('resolution',1080),'fps':opts.get('fps',0),'top':opts.get('top') if isinstance(opts.get('top'),(int,float)) else .32,'creator':creator,
            'captions':opts.get('captions',True) is not False,'hook_mode':opts.get('hook_mode') if opts.get('hook_mode') in ('ai','title','custom') else 'ai','hook_text':str(opts.get('hook_text') or '')[:70]}
 for k in styling.KEYS+brands.KEYS+hooks.KEYS:
  if opts.get(k) not in (None,''):sess.opts[k]=opts[k]
 LIVE[sess.id]=sess;sess.start();return sess.id

@app.post('/live/start')
def live_start(b:dict):
 import live_session
 try:target=live_session.parse_target(str(b.get('url','')))
 except ValueError as e:raise HTTPException(400,str(e))
 before=max(4,min(60,float(b.get('before',24))));after=max(2,min(40,float(b.get('after',14))))
 try:sid=start_live(target,b,None,before,after)
 except RuntimeError as e:raise HTTPException(400,str(e))
 return {'live':sid}

@app.get('/live-active')
def live_active():
 """The running live session, if any, so the page can re-attach to it after a reload."""
 for s_ in LIVE.values():
  if s_.state['status'] in ('starting','recording'):return {'live':s_.id}
 return {'live':None}

@app.get('/live/{lid}')
def live_state(lid:str):
 if lid not in LIVE:raise HTTPException(404,'Live session not found (the app was restarted).')
 return LIVE[lid].state

@app.post('/live/{lid}/clip-now')
def live_clip_now(lid:str,b:dict=None):
 if lid not in LIVE:raise HTTPException(404,'Live session not found.')
 try:secs=max(5,min(60,int((b or {}).get('seconds',30))))
 except (TypeError,ValueError):raise HTTPException(400,'seconds must be a number.')
 try:LIVE[lid].clip_now(secs)
 except RuntimeError as e:raise HTTPException(400,str(e))
 return {'ok':True}

@app.post('/live/{lid}/stop')
def live_stop(lid:str):
 if lid not in LIVE:raise HTTPException(404,'Live session not found.')
 LIVE[lid].stop();return {'ok':True}

@app.get('/supporters')
def supporters():
 """Names shown under 'Our supporters' (supporters.json). Only plain short text is served; add a person only with their OK."""
 try:raw=json.loads((ROOT/'supporters.json').read_text(encoding='utf-8')).get('supporters',[])
 except (OSError,ValueError,AttributeError):raw=[]
 out=[]
 for r in raw if isinstance(raw,list) else []:
  if not isinstance(r,dict):continue
  name=' '.join(str(r.get('name') or '').split())[:40]
  if not name:continue
  amount=' '.join(str(r.get('amount') or '').split())[:14]
  out.append({'name':name,'amount':amount})
 return {'supporters':out[:300]}

@app.get('/donate')
def donate():
 """Optional donate links (donate.json or NEONCLIPPING_DONATE_RAZORPAY / NEONCLIPPING_DONATE_PAYPAL). Only https links are served; nothing is unlocked by donating."""
 cfg={}
 try:cfg=json.loads((ROOT/'donate.json').read_text(encoding='utf-8'))
 except (OSError,ValueError):pass
 out={}
 for k in ('razorpay','paypal'):
  v=str(os.environ.get('NEONCLIPPING_DONATE_'+k.upper()) or cfg.get(k) or '').strip()
  if v.startswith('https://') and len(v)<300 and ' ' not in v:out[k]=v
 return out

@app.post('/feedback')
def feedback(b:dict):
 """A star rating (1-5) for a finished clip. Stored locally; the scoring weights are refitted from the ratings (learn.py)."""
 import learn
 file=str(b.get('file',''))
 try:rating=int(b.get('rating',0))
 except (TypeError,ValueError):rating=0
 if not file.isalnum() or not 1<=rating<=5:raise HTTPException(400,'Choose 1 to 5 stars for a finished clip.')
 f=DATA/(file+'.json')
 if not f.exists():raise HTTPException(404,'Clip not found.')
 m=json.loads(f.read_text(encoding='utf-8')).get('settings',{})
 if not m.get('features'):raise HTTPException(400,'This clip has no scoring data (made before ratings existed).')
 try:return learn.record(DATA,file,rating,m['features'],{'layout':m.get('layout'),'style':m.get('caption_style')})
 except ValueError as error:raise HTTPException(400,str(error))

@app.get('/feedback/summary')
def feedback_summary():
 import learn
 return learn.refit(DATA)

@app.get('/make/{job}')
def make_status(job:str):
 if job not in state:raise HTTPException(404,'Job unavailable after restart. Please retry.')
 return report.note_job_error(state[job])
@app.get('/status/{id}')
def status(id:str):return report.note_job_error(state.get(id,{'status':'error','error':'Server restarted. Paste the link again to retry.'}))

# ---- Report a problem (all user-triggered; see report.py)
@app.get('/report/info')
def report_info(note:str=''):
 return {'diagnostics':report.diagnostics(note),'issue_url':report.issue_url(note),'can_send':bool(report.report_url())}
@app.get('/report/download')
def report_download(note:str=''):
 from fastapi.responses import PlainTextResponse
 return PlainTextResponse(report.diagnostics(note,errors=40),headers={'Content-Disposition':'attachment; filename="neonclipping-diagnostics.txt"'})
@app.post('/report/send')
def report_send(b:dict):
 if b.get('consent') is not True:raise HTTPException(400,'Tick the box to allow sending first.')
 ok,message=report.send(str(b.get('note') or '')[:600])
 return {'ok':ok,'message':message}
@app.post('/report/log')
def report_log(b:dict):
 """The page reports errors it caught itself (a request that failed)."""
 report.log_error(str(b.get('stage') or 'page')[:80],str(b.get('error') or '')[:700]);return {'ok':True}
@app.get('/update/status')
def update_status():
 import updater
 busy=any(row.get('status') in ('running','queued','starting','recording') for row in list(state.values()))
 return updater.status(ROOT,busy)
@app.post('/update/apply')
def update_apply():
 import updater
 ok,msg=updater.apply(ROOT,lambda:any(row.get('status') in ('running','queued','starting','recording') for row in list(state.values())))
 if not ok:raise HTTPException(409,msg)
 return {'ok':True,'message':msg}

@app.post('/update/cancel')
def update_cancel():
 import updater
 ok,msg=updater.cancel()
 if not ok:raise HTTPException(409,msg)
 return {'ok':True,'message':msg}

@app.post('/update/rollback')
def update_rollback():
 """Optional recovery endpoint: restores the verified pre-update backup."""
 import updater
 ok,msg=updater.rollback(ROOT)
 if not ok:raise HTTPException(409,msg)
 return {'ok':True,'message':msg}

@app.post('/update/recover')
def update_recover():
 """Optional recovery endpoint: repairs an incomplete update from the backup."""
 import updater
 ok,msg=updater.recover(ROOT)
 if not ok:raise HTTPException(409,msg)
 return {'ok':True,'message':msg}

@app.get('/runtime')
def runtime():
 return {'active':[{'id':job,'status':row.get('status'),'stage':row.get('stage') or row.get('message','')} for job,row in list(state.items()) if row.get('status') in ('running','queued','starting','recording')]}
from reedit import attach as attach_reedit
attach_reedit(app,DATA,state,probe,export,app.neon['save'])

import bundles
bundles.attach(app,DATA)

import jobs
jobs.attach(app,DATA,state,{'make':make,'export':export,'transcribe':caption_job})

styling.attach(app,DATA)
import phone
phone.attach(app,DATA,ROOT)
import subtitles,facecam_detect,aiparts
subtitles.attach(app)
aiparts.attach(app)
facecam_detect.attach(app,DATA)
brands.attach(app,DATA)
hooks.attach(app)
import transcripts
transcripts.attach(app,DATA,state,probe,transcribe)
import vision
vision.attach(app,DATA,state,probe)

import creators
creators.attach(app,DATA,LIVE,lambda target,opts,cid:start_live(target,opts,cid))

if __name__=='__main__':
 lan=os.environ.get('NEONCLIPPING_LAN')=='1'      # phone remote: listen on the home network (PIN required, see phone.py); default is this PC only
 if lan:
  import phone as _ph;print('Phone access ON. Open one of these on your phone (same Wi-Fi):',', '.join(f"http://{ip}:{os.environ.get('NEONCLIPPING_PORT','8770')}/m" for ip in _ph.lan_ips()) or '(no Wi-Fi address found)')
 uvicorn.run(app,host='0.0.0.0' if lan else '127.0.0.1',port=int(os.environ.get('NEONCLIPPING_PORT','8770')))
