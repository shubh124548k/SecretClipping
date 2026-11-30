"""NeonClipping's native layout geometry, shared by browser preview and FFmpeg."""
import math

CATALOG = [
    ('stack', 'Face + gameplay', 'Camera above the action'),
    ('bottom', 'Gameplay + face', 'Camera below the action'),
    ('blur', 'Blurred fill', 'Keep the complete source'),
    ('fill', 'Fill screen', 'Full-frame centre crop with facecam'),
    ('game', 'Gameplay + face', 'Selected game area with a small facecam'),
    ('pip_tl', 'Camera top-left', 'Floating selected facecam'),
    ('pip_tr', 'Camera top-right', 'Floating selected facecam'),
    ('pip_bl', 'Camera bottom-left', 'Floating selected facecam'),
    ('pip_br', 'Camera bottom-right', 'Floating selected facecam'),
    ('circle', 'Circle camera', 'Round facecam above gameplay'),
    ('side', 'Side by side', 'Camera and gameplay columns'),
]

ASPECTS={'vertical':(1080,1920),'square':(1080,1080),'portrait':(1080,1350),'landscape':(1920,1080),'threefour':(1080,1440)}
CAM_FILLS=('cover','blur')

def valid_cam_fill(value):
    """One allowlist shared by the renderer, export validation and saved-clip re-edits."""
    if value not in CAM_FILLS:raise ValueError('Choose a facecam fill: cover or blur.')
    return value

def _even_round(value):
    """Nearest even pixel, half-up; never floors a fractional stacked panel."""
    n=int(math.floor(float(value)+.5))
    return n+n%2

def output_settings(body):
    aspect=str(body.get('aspect','vertical'))
    if aspect not in ASPECTS:raise ValueError('Choose a supported aspect ratio.')
    resolution=int(body.get('resolution',1080));fps=int(body.get('fps') or 0)
    if resolution not in (720,1080,2160) or fps not in (0,24,30,60):raise ValueError('Choose 720, 1080 or 2160 and a supported frame rate.')
    width,height=ASPECTS[aspect];scale=resolution/1080
    return int(width*scale)//2*2,int(height*scale)//2*2,fps

def text_positions(name, top=.32, caption_y=1450, width=1080, height=1920):
    spec=geometry(name,top,width,height)
    cam=next((layer for layer in spec['layers'] if layer['source']=='cam'),None)
    hook_y=260*height/1920;position=caption_y*height/1920
    if cam and cam['y']<100*height/1920:hook_y=cam['y']+cam['h']+30*height/1920
    if name=='side':hook_y=260*height/1920
    if caption_y==1450 and cam and cam['y']>900*height/1920:position=min(position,cam['y']-120*height/1920)
    # Keep both anchors on the canvas even when a stacked panel takes the full allowed 50%.
    return {'hook_y':max(0,min(height,round(hook_y))),'caption_y':max(0,min(height,round(position)))}

def geometry(name, top=.32, width=1080, height=1920):
    if name not in {x[0] for x in CATALOG}:raise ValueError('Choose a valid layout.')
    top=float(top)
    if not math.isfinite(top) or not .2<=top<=.5:raise ValueError('Face size must be between 20% and 50%.')
    h=_even_round(top*height)
    full={'source':'full','x':0,'y':0,'w':width,'h':height};game={**full,'source':'game'}
    if name=='blur':return {'mode':'blur','layers':[],'width':width,'height':height}
    if name in ('fill','game'):
        # Even full-frame and gameplay-only choices keep a small tracked facecam so the creator is never lost.
        w=min(int(top*width)//2*2,int(height*.45)//2*2)
        size=int(w*.9)//2*2
        margin=int(width*36/1080)//2*2
        cam={'source':'cam','x':width-w-margin,'y':round(72*height/1920),'w':w,'h':size}
        layers=[full if name=='fill' else game,cam]
    elif name in ('stack','bottom'):
        cam={'source':'cam','x':0,'y':0 if name=='stack' else height-h,'w':width,'h':h}
        layers=[{**game,'y':h if name=='stack' else 0,'h':height-h},cam]
    elif name=='side':
        w=int(top*width)//2*2;layers=[{**game,'x':w,'w':width-w},{'source':'cam','x':0,'y':0,'w':w,'h':height}]
    else:
        # A wide output must not make a square facecam taller than the frame.
        w=min(int(top*width)//2*2,int(height*.45)//2*2)
        size=w if name=='circle' else int(w*.9)//2*2
        margin=int(width*36/1080)//2*2
        layers=[game,{'source':'cam','x':width-w-margin if name in ('pip_tr','pip_br') else margin,
            'y':height-size-round(180*height/1920) if name in ('pip_bl','pip_br') else round(72*height/1920),
            'w':w,'h':size,'circle':name=='circle'}]
    return {'mode':'layers','layers':layers,'width':width,'height':height}

def _track_crop(track, source_size):
    """FFmpeg crop portion for a tracked facecam: one conservative size, smoothly interpolated x/y.

    Crop width/height are evaluated once by FFmpeg, so a moving/resizing overlay is covered by a union box;
    only the position follows the track. Points are (seconds, x, y, w, h) in source pixels.
    """
    if not isinstance(track, (list, tuple)) or not track:
        return None
    points = []
    for item in track:
        try:
            t, x, y, w, h = (float(item[k]) for k in ('t', 'x', 'y', 'w', 'h'))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(map(math.isfinite, (t, x, y, w, h))) or w < 2 or h < 2:
            continue
        points.append((t, x, y, w, h))
    if not points:
        return None
    points.sort(key=lambda p: p[0])
    sw = int(source_size[0]) if source_size and int(source_size[0]) > 0 else max(int(p[3] + p[1]) for p in points)
    sh = int(source_size[1]) if source_size and int(source_size[1]) > 0 else max(int(p[4] + p[2]) for p in points)
    w = max(2, int(max(p[3] for p in points)) // 2 * 2)
    h = max(2, int(max(p[4] for p in points)) // 2 * 2)
    w, h = min(w, sw), min(h, sh)
    max_x, max_y = max(0, sw - w), max(0, sh - h)

    def expression(index):
        last = points[-1][index]
        expr = f'{last:.2f}'
        for i in range(len(points) - 2, -1, -1):
            t0, t1 = points[i][0], points[i + 1][0]
            if t1 - t0 < .001:
                continue
            a, b = points[i][index], points[i + 1][index]
            expr = f'if(between(t,{t0:.3f},{t1:.3f}),{a:.2f}+({b:.2f}-{a:.2f})*(t-{t0:.3f})/{t1 - t0:.3f},{expr})'
        return "'clip(" + expr + f",0,{max_x if index == 1 else max_y})'"

    return w, h, expression(1), expression(2)


def render_graph(name, rects, top=.32, width=1080, height=1920, cam_fx='', cam_track=None, source_size=None, cam_fill='cover'):
    cam_fill=valid_cam_fill(cam_fill)
    spec = geometry(name, top, width, height)
    if spec['mode'] == 'blur':
        bw,bh=max(2,width//8*2),max(2,height//8*2)
        return f'[0:v]split=2[b][f];[b]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur=8:2,scale={width}:{height}[bg];[f]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]'
    layers = spec['layers']; parts=[]
    if len(layers)>1: parts.append('[0:v]split='+str(len(layers))+''.join(f'[s{i}]' for i in range(len(layers))))
    track = _track_crop(cam_track, source_size) if cam_track else None
    for i, layer in enumerate(layers):
        source = f'[s{i}]' if len(layers)>1 else '[0:v]'
        crop = ''
        if layer['source'] != 'full':
            x,y,w,h = rects[0 if layer['source']=='cam' else 1]
            if layer['source'] == 'cam' and track:
                tw,th,tx,ty = track
                crop = f'crop={tw}:{th}:{tx}:{ty},'
            else:
                crop = f'crop={w}:{h}:{x}:{y},'
        w,h = layer['w'],layer['h']
        mask = ''
        if layer.get('circle'):
            mask = ",format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='if(lte(pow(X-W/2,2)+pow(Y-H/2,2),pow(min(W,H)/2,2)),255,0)'"
        look = cam_fx if layer['source'] == 'cam' else ''
        cam_layer = layer['source'] == 'cam'
        if cam_layer and cam_fill=='blur':
            # Opt-in legacy look: keep the sharp webcam at its natural aspect ratio and fill the rest of
            # the slot with a soft copy of the same source. Still available; never the default.
            parts.append(source+f'split=2[cam_bg{i}][cam_fg{i}]')
            parts.append(f'[cam_bg{i}]'+crop+f'scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,'
                         f'crop={w}:{h},boxblur=12:4,setsar=1[cam_bg{i}o]')
            parts.append(f'[cam_fg{i}]'+crop+f'scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,'
                         f'setsar=1'+look+f'[cam_fg{i}o]')
            chain = f'[cam_bg{i}o][cam_fg{i}o]overlay=(W-w)/2:(H-h)/2:shortest=1'+mask
        elif cam_layer:
            # Default: cover-crop the tracked face box into the whole slot. No blur, no bars, no pad and
            # no border; the crop is centred on the face box, so the subject survives the aspect change.
            chain = source+crop+f'scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos'
            chain += f',crop={w}:{h},setsar=1'+look+mask
        else:
            chain = source+crop+f'scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos'
            chain += f',crop={w}:{h},setsar=1'+look+mask
        parts.append(chain+f'[p{i}]')
    first = layers[0]
    parts.append(f"[p0]pad={width}:{height}:{first['x']}:{first['y']}:black[b0]")
    for i, layer in enumerate(layers[1:],1):
        parts.append(f"[b{i-1}][p{i}]overlay={layer['x']}:{layer['y']}:shortest=1[b{i}]")
    parts.append(f'[b{len(layers)-1}]null[base]')
    return ';'.join(parts)
