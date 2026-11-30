"""Independent word-timed ASR, editable transcript and styled ASS/SRT."""
from pathlib import Path
from translit import to_hinglish
import json,math,os,threading,subprocess
import storage
MODELS={}
ROMAN_PROMPT='Aaj hum GTA 6 ke baare mein baat karenge, yeh bahut mast hai. Kya haal hai bhai, chalo shuru karte hain. Matlab ekdum sahi hai, nahi yaar, bilkul.'
DEVA_PROMPT='यह हिंदी और अंग्रेज़ी में गेमिंग वीडियो है। GTA, गेमप्ले, क्लिपिंग, वीडियो, टूल।'

def large_v3():
    snaps=list((storage.hf_hub_dir()/'models--Systran--faster-whisper-large-v3/snapshots').glob('*'))
    return str(snaps[0]) if snaps else 'large-v3'

def _best_hindi():
    """Prefer local large-v3 for Auto/Hindi/Hinglish when enough GPU memory is free.

    UI Auto promises Hindi -> Hinglish; without this gate a Hindi clip silently fell
    back to the distilled/small model. An explicit caller-supplied model still wins.
    """
    try:
        if os.environ.get('NEONCLIPPING_CPU')=='1':return ''
        free=int(subprocess.run(['nvidia-smi','--query-gpu=memory.free','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=5).stdout.split()[0])
        if free>=3400:return large_v3()
    except Exception:pass
    return ''

def _load(WhisperModel,spec,data):
    """GPU first (int8_float16, ~10x faster than CPU), CPU int8 as fallback. Never crashes on a missing CUDA runtime."""
    import sys
    site=Path(sys.prefix)/'Lib'/'site-packages'/'nvidia'
    for sub in ('cublas','cudnn'):
        b=site/sub/'bin'
        if b.exists():
            try:os.add_dll_directory(str(b))
            except (OSError,AttributeError):pass
            os.environ['PATH']=str(b)+os.pathsep+os.environ['PATH']
    big=('large-v3' in spec) and ('turbo' not in spec)
    if big:                       # large-v3 spilling out of a full 6 GB GPU measured 384 s vs 87 s on the CPU for a 30 s clip
        try:
            free=int(subprocess.run(['nvidia-smi','--query-gpu=memory.free','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=5).stdout.split()[0])
        except Exception:free=0
        big=free<3400
    try:                          # no NVIDIA/CUDA here (a Mac, a laptop without a GPU): skip the doomed GPU attempt
        import ctranslate2;has_cuda=ctranslate2.get_cuda_device_count()>0
    except Exception:has_cuda=True   # cannot tell: keep the old behaviour (try the GPU, fall back to CPU)
    if os.environ.get('NEONCLIPPING_CPU')!='1' and not big and has_cuda:
        try:
            m=WhisperModel(spec,device='cuda',compute_type='int8_float16',download_root=str(data/'models'))
            list(m.transcribe(__import__('numpy').zeros(16000,dtype='float32'))[0])   # prove cuDNN/cuBLAS really load
            return m
        except Exception:pass
    return WhisperModel(spec,device='cpu',compute_type='int8',cpu_threads=max(1,(os.cpu_count() or 4)-2),download_root=str(data/'models'))
def ascii_fold(text):
    """Hinglish is written in plain English letters: fold accents (nosga, funcao) and drop stray non-Latin symbols Whisper hallucinates."""
    import unicodedata
    folded=''.join(c for c in unicodedata.normalize('NFKD',text) if not unicodedata.combining(c))
    return ''.join(c for c in folded if ord(c)<128 or c in '’‘“”…।')

REPEAT_GAP_SECONDS=1.0
def collapse_repeats(words,limit=3):
    """Whisper sometimes loops on noisy audio ("chal chal chal chal chal ..."). A word said more than `limit` times in a row is cut back to `limit`
    (Hindi really does say "bhaag bhaag bhaag", so three in a row stay). A real gap between repeats is commentary, not a loop."""
    out=[];run=0;prev=None;prev_end=None
    for w in words:
        key=w['text'].lower().strip('.,!?;:।॥…')
        gap=None
        if key==prev and prev_end is not None:
            try:gap=float(w.get('start'))-float(prev_end)
            except (KeyError,TypeError,ValueError,OverflowError):gap=None
        continuous=gap is None or gap<=REPEAT_GAP_SECONDS
        run=run+1 if key==prev and continuous else 1
        prev=key
        try:prev_end=float(w.get('end'))
        except (KeyError,TypeError,ValueError,OverflowError):prev_end=None
        if key and run>limit:continue
        out.append(w)
    return out

DEVARANGE=('\u0900','\u097f')
def has_devanagari(text):
    """True only when Devanagari letters are actually present (matras alone do not count)."""
    return any(DEVARANGE[0]<=ch<=DEVARANGE[1] for ch in str(text))

def romanize_hindi_words(words):
    """Idempotent script conversion for supplied words: only Devanagari tokens change.
    Latin English/Hinglish words, accents and all timestamps are preserved. Input is not mutated."""
    out=[]
    for word in words:
        text=str(word.get('text',''))
        if has_devanagari(text):text=ascii_fold(to_hinglish(text)).strip()
        if text:out.append({**word,'text':text})
    return out

def normalize_supplied_words(words,language=None):
    """Export policy for user/imported words. Explicit Hindi stays Devanagari; Hinglish and
    Auto-with-Devanagari become Latin without touching already-Latin words or times."""
    if not isinstance(words,list) or language=='hi':return words
    if language=='hinglish' or (language is None and any(has_devanagari(w.get('text','')) for w in words if isinstance(w,dict))):
        return romanize_hindi_words(words)
    return words

TURBO_FILES=('model.bin','config.json','tokenizer.json','vocabulary.json')
def _turbo_spec():
    """Path of a COMPLETE local high-quality model snapshot; never triggers a download.

    A half-finished turbo snapshot used to fail with "Cannot load the vocabulary".
    A complete local large-v3 snapshot is the offline fallback before 'small'.
    """
    repo='mobiuslabsgmbh/faster-whisper-large-v3-turbo'
    snaps=storage.hf_hub_dir()/('models--'+repo.replace('/','--')+'/snapshots')
    ok=[p for p in snaps.glob('*') if all((p/f).exists() for f in TURBO_FILES)] if snaps.exists() else []
    if ok:return str(ok[0])
    try:
        big=large_v3()
        if big!='large-v3' and all((Path(big)/f).exists() for f in TURBO_FILES):return big
    except Exception:pass
    return 'small'

LOCK=threading.Lock()
ASR_CONTEXT=1.0   # one second of acoustic context on both sides; exported word times stay relative to the requested range

def transcribe(source,start,end,data,report=lambda message:None,language=None,model=None):
    from faster_whisper import WhisperModel
    spec=model or os.environ.get('FACECAM_ASR_MODEL','') or (_best_hindi() if language in (None,'hi','hinglish') else '')
    if not spec:
        spec=_turbo_spec()
    model_tag=Path(spec).name[:14]
    # Roman Hinglish now uses a different prompt; the suffix prevents stale Devanagari-prompt words.
    suffix='-roman' if language=='hinglish' else ''
    key=f'{source.stem}-{start:.2f}-{end:.2f}-{language or "auto"}-{model_tag}-v5{suffix}'
    cached=data/(key+'.words.json')
    if cached.exists():return json.loads(cached.read_text(encoding='utf-8'))
    report('Loading local speech model')
    duration=end-start
    crop_start=max(0,start-ASR_CONTEXT)
    crop_end=end+ASR_CONTEXT
    left=start-crop_start
    with LOCK:
        MODEL=MODELS.get(spec)
        if MODEL is None:
            MODEL=MODELS[spec]=_load(WhisperModel,spec,data)
        audio=data/(key+'.wav')
        subprocess.run(['ffmpeg','-y','-v','error','-ss',str(crop_start),'-t',str(crop_end-crop_start),'-i',str(source),'-vn','-ac','1','-ar','16000',str(audio)],capture_output=True,check=True,timeout=300)
        try:
            report('Transcribing selected clip locally')
            # Hindi speech stays Hindi for the model; the prompt controls the OUTPUT SCRIPT.
            # Roman Hinglish finally uses ROMAN_PROMPT instead of the unused constant (was DEVA_PROMPT for both).
            prompt=DEVA_PROMPT if language=='hi' else ROMAN_PROMPT if language=='hinglish' else None
            segments,info=MODEL.transcribe(str(audio),beam_size=5,language=('hi' if language=='hinglish' else language) or None,initial_prompt=prompt,word_timestamps=True,vad_filter=True,condition_on_previous_text=False)
            words=[]
            for segment in segments:
                for w in segment.words or []:
                    text=w.word.strip()
                    # Auto mode promises "Hindi -> Hinglish": romanize only when Whisper actually detected Hindi.
                    # Explicit 'hi' stays Devanagari; English/other languages and every timestamp are untouched.
                    auto_hindi=language is None and str(getattr(info,'language','')).startswith('hi')
                    if language=='hinglish' or auto_hindi:
                        # Romanize only Devanagari tokens. Already-Latin words (English or code-switched)
                        # pass through exactly as Whisper heard them: no translation, accent-stripping or correction.
                        if has_devanagari(text):text=ascii_fold(to_hinglish(text)).strip()
                    if not text or not w.end>w.start:continue
                    # Shift padded-crop times back to the requested range. Words spanning a boundary are
                    # clamped instead of dropped, so first/last syllables keep their original alignment.
                    a=round(w.start-left,3);z=round(w.end-left,3)
                    if z<=0 or a>=duration:continue
                    a=round(max(0,a),3);z=round(min(duration,z),3)
                    if z>a:words.append({'start':a,'end':z,'text':text})
            words=collapse_repeats(words)
            result={'words':words,'language':info.language,'duration':duration,'model':model_tag}
            # An empty pass (VAD gating, music-only audio, a failed decode) is not a
            # valid transcript. Caching it would permanently hide real speech.
            if words:cached.write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8')
            return result
        finally:audio.unlink(missing_ok=True)

def stamp(t,ass=False):
    units=int(round(max(0,float(t))*(100 if ass else 1000)));h,units=divmod(units,(360000 if ass else 3600000));m,units=divmod(units,(6000 if ass else 60000));s,u=divmod(units,(100 if ass else 1000))
    return f'{h}:{m:02}:{s:02}.{u:02}' if ass else f'{h:02}:{m:02}:{s:02},{u:03}'

# Five original motion-caption identities. ASS colours are BGR; all motion stays inside existing \t/fad tags.
DEFAULT_CAPTION_STYLE='pulse'
STYLES={
 'pulse':{'name':'Pulse Motion','font':'Arial Black','rest':'&H00F7F7F7&','active':'&H00FFE95B&',
          'extra':r'\b1\bord4\3c&H002A1238&\shad4\4c&H90000000&\blur0.6','size':72,'pop':112,
          'attack':90,'release':180,'colour':45,'lead':'','case':'upper'},
 'flow':{'name':'Flow','font':'Arial','rest':'&H00FCFAF8&','active':'&H00D0F3A7&',
         'extra':r'\b0\bord3\3c&H0010181A&\shad2\4c&H70000000&\blur0.4','size':68,'pop':102,
         'attack':140,'release':240,'colour':110,'lead':'fad(110,60)','case':'keep'},
 'depth':{'name':'Depth Strike','font':'Arial Black','rest':'&H00FFFFFF&','active':'&H0057C8FF&',
          'extra':r'\b1\bord6\3c&H000A0A0A&\shad6\4c&H90000000&\blur0.2','size':76,'pop':116,
          'attack':70,'release':150,'colour':30,'lead':'fad(50,0)','case':'upper'},
 'wave':{'name':'Sync Wave','font':'Arial Black','rest':'&H00F2F8FF&','active':'&H00FFB778&',
         'extra':r'\b1\bord5\3c&H000F1B2A&\shad4\4c&H7A000000&\blur0.5','size':70,'pop':106,
         'attack':65,'release':140,'colour':55,'lead':'','case':'keep','wave':True},
 'cinematic':{'name':'Cinematic Motion','font':'Arial','rest':'&H00E8F7FF&','active':'&H00A0D9FF&',
              'extra':r'\b0\bord4\3c&H00141A22&\shad3\4c&H88000000&\blur0.3','size':64,'pop':103,
              'attack':140,'release':260,'colour':110,'lead':'fad(140,100)','case':'keep','two_lines':True},
}
CAPTION_STYLES=STYLE_NAMES=tuple(STYLES)
STYLE_LABELS={key:profile['name'] for key,profile in STYLES.items()}
# Saved clips keep their original value; rendering resolves it to the closest original replacement.
LEGACY_STYLES={'gta':'pulse','bold':'depth','hormozi':'pulse','mrbeast':'depth','clean':'flow','karaoke':'flow'}
VALID_STYLES=frozenset(STYLES)|frozenset(LEGACY_STYLES)

def resolve_style(style):
    """Map legacy saved presets to the new original styles without rewriting stored settings."""
    if style in STYLES:return style
    if style in LEGACY_STYLES:return LEGACY_STYLES[style]
    return DEFAULT_CAPTION_STYLE

def safe(text):return str(text).replace('\\','/').replace('{','(').replace('}',')').replace('\n',' ')

def display_width(text):
    """Approximate rendered width: Devanagari marks/matras add no cells; non-Latin bases count double."""
    import unicodedata
    def cells(ch):
        if unicodedata.category(ch).startswith('M'):return 0
        return 1 if ord(ch)<128 else 2
    return sum(cells(ch) for ch in str(text))

def group_words(words,max_words=4,max_chars=24,gap=0.45):
    """2-4 word caption groups that follow the speech: break after punctuation or a pause, never mid-phrase padding."""
    groups=[];cur=[]
    for i,w in enumerate(words):
        cur.append(w)
        nxt=words[i+1] if i+1<len(words) else None
        text=w['text'].rstrip()
        chars=sum(display_width(x['text'])+1 for x in cur)
        stop=nxt is None or len(cur)>=max_words or (len(cur)>=2 and (text[-1:] in '.?!,;:।…' or nxt['start']-w['end']>gap)) or (len(cur)>=2 and chars+display_width(nxt['text'])>max_chars)
        if stop:groups.append(cur);cur=[]
    # a lone trailing word reads badly: merge it into the previous group when that stays <=4 words
    if len(groups)>1 and len(groups[-1])==1 and len(groups[-2])<max_words and groups[-1][0]['start']-groups[-2][-1]['end']<gap:
        lone=groups.pop();groups[-1]+=lone       # (groups[-2]+=groups.pop() stored into the wrong group after the pop)
    if max_words>1 and len(groups)>1 and len(groups[-1])==1 and len(groups[-2])>=max_words:     # 4+1 -> 3+2
        groups[-1].insert(0,groups[-2].pop())
    return groups

def hook_lines(hook,width=17,max_lines=3):
    """Whole words only, 1-3 short centred lines (the old fixed-position hook ran off both screen edges)."""
    import textwrap
    words=safe(hook).split()
    text=' '.join(words)
    if len(text)>60:
        text=text[:60].rsplit(' ',1)[0]
    lines=textwrap.wrap(text,width=width) or ['']
    return lines[:max_lines]

BS=chr(92)
ANIMS=('highlight','pop_in','pop_in_line','one_by_one','build_up','full_line')

def _usable_word(word):
    """Only finite, ordered intervals reach the renderer; the source word dict is never changed."""
    try:a=float(word['start']);z=float(word['end'])
    except (KeyError,TypeError,ValueError,OverflowError):return False
    return math.isfinite(a) and math.isfinite(z) and 0<=a<z

def _case(profile):
    mode=profile.get('case')
    return (lambda v:v.lower()) if mode=='lower' else (lambda v:v.upper()) if mode=='upper' else (lambda v:v)

def _join_chunks(chunks,two_lines):
    """Cinematic Motion gets a balanced two-line caption; other styles stay on one line."""
    if two_lines and len(chunks)>=3:
        mid=(len(chunks)+1)//2
        return ' '.join(chunks[:mid])+'\\N'+' '.join(chunks[mid:])
    return ' '.join(chunks)

def _motion_tags(profile,on,off,total,rest,active):
    """Controlled ASS transforms, clamped inside the current word's visible interval."""
    tags=[BS+'c'+rest]
    span=max(1,off-on)
    attack=max(20,min(profile['attack'],span//2))
    peak=min(off,on+attack)
    if profile.get('wave'):
        crest=min(total,peak+min(40,span//2))
        settle=min(total,crest+profile['release'])
    else:
        crest=peak
        settle=min(total,peak+profile['release'])
    if peak>on:tags.append(BS+f't({on},{peak},'+BS+f'fscx{profile["pop"]}'+BS+f'fscy{profile["pop"]})')
    if profile.get('wave') and crest>peak:tags.append(BS+f't({peak},{crest},'+BS+'fscx103'+BS+'fscy103)')
    if settle>crest:tags.append(BS+f't({crest},{settle},'+BS+'fscx100'+BS+'fscy100)')
    colour_on=min(off,on+profile['colour'])
    if colour_on>on:tags.append(BS+f't({on},{colour_on},'+BS+'c'+active+')')
    else:tags.append(BS+'c'+active)
    colour_off=min(total,off+profile['colour'])
    if off<total and colour_off>off:tags.append(BS+f't({off},{colour_off},'+BS+'c'+rest+')')
    return tags

def write(words,style,folder,name,hook='',position=1450,hook_y=300,width=1080,height=1920,anim='highlight',appearance=None):
    from brands import appearance as validate_appearance,ass_color
    custom=validate_appearance(appearance or {})
    style=resolve_style(style)
    profile=STYLES[style]
    words=[w for w in words if _usable_word(w)]
    scale=min(width/1080,height/1920)
    # Font fallback resolves Hindi through installed Windows Nirmala UI.
    ass=['[Script Info]','ScriptType: v4.00+',f'PlayResX: {width}',f'PlayResY: {height}','WrapStyle: 2',
         '[V4+ Styles]','Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding',
         'Style: Main,Arial,72,&H00FFFFFF,&H0000FFFF,&H00100B18,&H99000000,-1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1',
         '[Events]','Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text']
    font=custom.get('caption_font')
    if not font and any(has_devanagari(w['text']) for w in words):font='Nirmala UI'   # installed Windows Devanagari font; no download
    font=font or profile['font']
    ass[7]=ass[7].replace('Main,Arial,','Main,'+font+',')
    font_size=custom.get('caption_size',profile['size'])
    srt=[];groups=group_words(words,max_words=custom.get('caption_max_words',4),max_chars=int((width-100*width/1080)/(font_size*scale*0.62)))
    for i,group in enumerate(groups):
        if not group:continue
        begin=group[0]['start'];end=group[-1]['end']
        line=' '.join(safe(w['text']) for w in group)
        srt.append(f'{i+1}\n{stamp(begin)} --> {stamp(end)}\n{line}\n')
        rest=profile['rest'];active=profile['active'];extra=profile['extra'];size=profile['size'];pop=profile['pop']
        rest=ass_color(custom['caption_color']) if 'caption_color' in custom else rest
        active=ass_color(custom['caption_active']) if 'caption_active' in custom else active
        if 'caption_outline' in custom:extra+=BS+'3c'+ass_color(custom['caption_outline'])
        size=round(custom.get('caption_size',size)*scale)
        cs=_case(profile)
        pos=BS+'pos('+str(width//2)+','+str(position)+')'+BS+'fs'+str(size)+extra
        if anim=='full_line':
            text='{'+pos+BS+'c'+rest+BS+'fad(90,0)}'+_join_chunks([cs(safe(w['text'])) for w in group],profile.get('two_lines'))
            ass.append(f'Dialogue: 1,{stamp(begin,True)},{stamp(end,True)},Main,,0,0,0,,{text}')
            continue
        # Highlight/pop_in_line keep the whole group on one ASS layer. Emitting one Dialogue per word used to put
        # several identical full-line events at the same \pos; players could show them as overlapping duplicate
        # captions. Inline \t colour/scale changes give the same karaoke look with exactly one Event per group.
        if anim in ('highlight','pop_in_line'):
            def ms(value):return int(round(max(0.0,float(value))*1000))
            total=ms(end-begin);chunks=[]
            lead=(BS+'fscx82'+BS+'fscy82'+BS+'t(0,140,'+BS+'fscx100'+BS+'fscy100)'+BS+'fad(80,0)') if anim=='pop_in_line' else (BS+profile['lead'] if profile['lead'] else '')
            for n,word in enumerate(group):
                t=cs(safe(word['text']))
                a=max(begin,word['start']);b=group[n+1]['start'] if n+1<len(group) else end
                if n+1<len(group):b=min(b,max(word['end'],a)+0.8)      # quiet part: the line goes away instead of hanging on screen
                if b<=a:continue
                on=ms(a-begin);off=ms(b-begin)
                if total>1:
                    on=min(on,total-1);off=max(on+1,min(off,total))
                    tags=_motion_tags(profile,on,off,total,rest,active)
                else:tags=[BS+'c'+rest]
                chunks.append('{'+''.join(tags)+'}'+t)
            text='{'+pos+lead+'}'+_join_chunks(chunks,profile.get('two_lines'))
            ass.append(f'Dialogue: 1,{stamp(begin,True)},{stamp(end,True)},Main,,0,0,0,,{text}')
            continue
        for n,word in enumerate(group):
            a=max(begin,word['start']);b=group[n+1]['start'] if n+1<len(group) else end
            if n+1<len(group):b=min(b,max(word['end'],a)+0.8)      # quiet part: the line goes away instead of hanging on screen
            if b<=a:continue
            if anim=='one_by_one':visible=[n]
            elif anim in ('build_up','pop_in'):visible=list(range(n+1))
            else:visible=list(range(len(group)))          # highlight, pop_in_line
            chunks=[]
            for k in visible:
                t=cs(safe(group[k]['text']));newest=(k==n)
                if newest and (pop or anim in ('pop_in','one_by_one')):
                    pp=str(pop or 118);attack=profile['attack'];settle=attack+profile['release']
                    chunks.append('{'+BS+'c'+active+BS+'fscx100'+BS+'fscy100'+BS+f't(0,{attack},'+BS+'fscx'+pp+BS+'fscy'+pp+')'+BS+f't({attack},{settle},'+BS+'fscx100'+BS+'fscy100)}'+t+'{'+BS+'fscx100'+BS+'fscy100}')
                else:chunks.append('{'+BS+'c'+(active if newest else rest)+'}'+t)
            lead=''
            if n==0 and anim=='pop_in_line':lead=BS+'fscx82'+BS+'fscy82'+BS+'t(0,140,'+BS+'fscx100'+BS+'fscy100)'+BS+'fad(80,0)'
            elif n==0 and profile['lead']:lead=BS+profile['lead']
            text='{'+pos+lead+'}'+_join_chunks(chunks,profile.get('two_lines'))
            ass.append(f'Dialogue: 1,{stamp(a,True)},{stamp(b,True)},Main,,0,0,0,,{text}')
    if hook.strip():
        import hooks
        lines=hook_lines(hook,width=max(12,int(width/(82*scale*.6))))
        ass.extend(hooks.events(lines,width,height,hook_y,scale,appearance or {}))
    (folder/(name+'.ass')).write_text('\n'.join(ass),encoding='utf-8')
    (folder/(name+'.srt')).write_text('\n'.join(srt),encoding='utf-8')
    return name+'.ass',name+'.srt'
