import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import facecam_detect as F
import layouts
import storage


def make(path, box):
    """1280x720 moving test pattern; optionally a static framed 'webcam' box ('tr' / 'bl' / None)."""
    base = ['ffmpeg', '-y', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'testsrc2=s=1280x720:r=30:d=12']
    if box is None:
        cmd = base + ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)]
    else:
        pos = 'W-w-4:4' if box == 'tr' else '6:H-h-6'
        cmd = base + ['-f', 'lavfi', '-i', 'color=c=0x303a44:s=300x170:r=30:d=12', '-filter_complex',
                      f"[1:v]drawbox=x='30*sin(t)+100':y=60:w=70:h=70:color=0xd0a080:t=fill,pad=306:176:3:3:white[cam];[0:v][cam]overlay={pos}",
                      '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)]
    subprocess.run(cmd, check=True, capture_output=True)


def iou(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    return ix * iy / (aw * ah + bw * bh - ix * iy)


@unittest.skipIf(F.cv2 is None or not F.MODEL.exists(), 'OpenCV or the face model is missing')
class Facecam(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=str(storage.TMP_ROOT))
        cls.dir = Path(cls.tmp.name)
        for name in ('tr', 'bl', None):
            make(cls.dir / f'{name}.mp4', name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def cands(self, name):
        gray = F._gray_small(F.sample_frames(self.dir / f'{name}.mp4'))
        return F.candidates(gray)[0]

    def test_border_search_finds_a_framed_box_in_a_corner(self):
        # expected box in 320x180 coordinates: 306x176 at (W-306-4, 4) of 1280x720 -> /4
        want = (int((1280 - 306 - 4) / 4), 1, int(306 / 4), int(176 / 4))
        got = [(c['x0'], c['y0'], c['w'], c['h']) for c in self.cands('tr')]
        self.assertTrue(any(iou(g, want) > .75 for g in got), got[:5])

    def test_bottom_left_box(self):
        want = (int(6 / 4), int((720 - 176 - 6) / 4), int(306 / 4), int(176 / 4))
        got = [(c['x0'], c['y0'], c['w'], c['h']) for c in self.cands('bl')]
        self.assertTrue(any(iou(g, want) > .75 for g in got), got[:5])

    def test_plain_footage_has_no_corner_candidates(self):
        # the test pattern has a static box in the middle of the picture, but nothing anchored at a frame edge
        self.assertEqual([c for c in self.cands('None') if c['corner'] == 'edge'], [])

    def test_no_face_means_no_facecam(self):
        # a static framed box WITHOUT a face is a HUD panel, not a webcam: the answer must be "no facecam"
        for name in ('tr', 'bl', 'None'):
            r = F.detect(self.dir / f'{name}.mp4')
            self.assertFalse(r['found'], (name, r))
            self.assertIn('reason', r)

    def test_result_shape_when_found(self):
        originals = (F.detect_from_frames, F.sample_frames)
        try:
            F.detect_from_frames = lambda frames, faces=None, times=None: {
                'found': True, 'cam': {'x': .8, 'y': 0, 'w': .2, 'h': .3}, 'confidence': .9}
            F.sample_frames = lambda path, n=14, with_times=False: (None, [0.0]) if with_times else None
            out = F.detect('whatever.mp4')
        finally:
            F.detect_from_frames, F.sample_frames = originals
        # A top-right camera leaves the full-height strip to its left as gameplay, not the whole frame.
        self.assertEqual(out['game']['x'], 0.0)
        self.assertAlmostEqual(out['game']['w'], out['cam']['x'])  # gameplay stops where the camera starts
        self.assertEqual(out['game']['h'], 1.0)
        self.assertGreater(out['cam']['x'], .8)               # inset so no border line leaks into the clip
        self.assertTrue(out['limitation'])

    def test_complement_rect_uses_the_clean_gameplay_strip(self):
        self.assertEqual(F.complement_rect({'x': .76, 'y': 0, 'w': .24, 'h': .3}),
                         {'x': 0.0, 'y': 0.0, 'w': .76, 'h': 1.0})
        top = F.complement_rect({'x': 0, 'y': 0, 'w': 1, 'h': .28})
        self.assertGreater(top['h'], .7)                       # bottom gameplay, not the webcam strip

    def test_track_boxes_follow_position_without_leaving_the_frame(self):
        points = [{'i': 0, 'cx': .80, 'cy': .1, 'fw': .05, 'fh': .12, 'score': .8},
                  {'i': 1, 'cx': .78, 'cy': .12, 'fw': .06, 'fh': .13, 'score': .8}]
        boxes = F._boxes_from_track(points, [2.0, 3.0])
        self.assertEqual(len(boxes), 2)
        self.assertLess(boxes[1]['x'], boxes[0]['x'])          # follows the move
        for b in boxes:
            self.assertGreaterEqual(b['x'], 0)
            self.assertGreaterEqual(b['y'], 0)
            self.assertLessEqual(b['x'] + b['w'], 1.0)
            self.assertLessEqual(b['y'] + b['h'], 1.0)

    def test_borderless_consensus_survives_a_webcam_position_shift(self):
        # Original face-only fallback accepted a face that repeats near an edge even when it moves between two
        # stable positions. The strict one-track fallback broke the 661fc stream into 7/5/2-frame tracks and rejected it.
        detections, motion = F._face_detections_by_frame, F._crop_motion
        try:
            F._face_detections_by_frame = lambda frames, faces: [
                [(.15 + .01 * (i % 2), .75 - .30 * (i >= 12), .09, .20, .93)] for i in range(14)]
            F._crop_motion = lambda *args, **kwargs: 12.0
            result = F.borderless_face([None] * 14, [float(i) * 10 for i in range(14)], object())
        finally:
            F._face_detections_by_frame, F._crop_motion = detections, motion
        self.assertTrue(result['found'])
        self.assertEqual(result['method'], 'face-only')
        self.assertGreaterEqual(result['face_rate'], .60)
        self.assertEqual(len(result['cam_track']), 12)
        self.assertLess(result['cam']['x'], .20)
        self.assertGreater(result['cam']['y'], .40)

    def test_face_only_fallback_runs_after_the_strict_tracker(self):
        gray_small, candidates, track, fallback = F._gray_small, F.candidates, F.face_track, F.borderless_face
        try:
            F._gray_small = lambda frames: None
            F.candidates = lambda gray: ([], 0.0)
            F.face_track = lambda frames, times, faces: None
            F.borderless_face = lambda frames, times, faces: {
                'found': True, 'method': 'face-only', 'cam': {'x': .05, 'y': .5, 'w': .2, 'h': .4}}
            out = F.detect_from_frames([None, None], faces=object(), times=[0.0, 1.0])
        finally:
            F._gray_small, F.candidates, F.face_track, F.borderless_face = gray_small, candidates, track, fallback
        self.assertTrue(out['found'])
        self.assertEqual(out['method'], 'face-only')

    def test_all_layouts_render_with_crop_and_track(self):
        rects = [(900, 20, 280, 180), (0, 20, 1000, 700)]
        track = [{'t': 0.0, 'x': 900, 'y': 20, 'w': 280, 'h': 180},
                 {'t': 4.0, 'x': 880, 'y': 30, 'w': 280, 'h': 180}]
        for name, *_ in layouts.CATALOG:
            graph = layouts.render_graph(name, rects, .32, 1080, 1920, cam_track=track, source_size=(1280, 720))
            self.assertIn('[base]', graph, name)
            if name == 'blur':
                self.assertEqual(layouts.geometry(name, .32, 1080, 1920)['layers'], [])
            else:
                self.assertIn('crop=', graph, name)         # fill and gameplay-only also keep a facecam crop
            if name in ('stack', 'bottom', 'fill', 'game', 'pip_tl', 'pip_tr', 'pip_bl', 'pip_br', 'circle', 'side'):
                self.assertIn('between(t,', graph, name)   # FFmpeg evaluates crop x/y per frame by default
            if name == 'side':
                self.assertNotIn('boxblur', graph)     # default is a sharp cover crop
                blurred = layouts.render_graph(name, rects, .32, 1080, 1920,
                                               cam_track=track, source_size=(1280, 720),
                                               cam_fill='blur')
                self.assertIn('force_original_aspect_ratio=decrease', blurred)
                self.assertIn('boxblur=12:4', blurred)   # deliberate legacy fill is still selectable
            if name == 'game':
                self.assertIn('crop=1000:700:0:20', graph)     # selected gameplay, never the full frame


class RenderHandoff(unittest.TestCase):
    def test_clip_track_keeps_outside_anchors_for_interpolation(self):
        import app
        track = [{'t': 160.0, 'x': .8, 'y': .1, 'w': .15, 'h': .2},
                 {'t': 50.0, 'x': .7, 'y': .2, 'w': .15, 'h': .2},
                 {'t': 105.0, 'x': .75, 'y': .15, 'w': .15, 'h': .2}]
        points = app.clip_cam_track(track, 100.0, 108.0, 1920, 1070)
        self.assertEqual([p['t'] for p in points], [-50.0, 5.0, 60.0])
        self.assertEqual(points[1]['x'], int(.75 * 1920))
        self.assertEqual(points[0]['y'], int(.2 * 1070))

    def test_ui_sends_the_actual_auto_checkbox_on_both_paths(self):
        script = (ROOT / 'app.js').read_text(encoding='utf-8')
        self.assertIn('function camAutoWanted()', script)
        self.assertIn('box?!!box.checked:!rectEdited||rectAuto', script)
        self.assertGreaterEqual(script.count('cam_auto:camAutoWanted()'), 2)
        self.assertGreaterEqual(script.count('cam_manual:!camAutoWanted()'), 2)
        extras = (ROOT / 'extras.js').read_text(encoding='utf-8')
        self.assertIn('const autoCam = !!($(\'cam-auto\') && $(\'cam-auto\').checked);', extras)
        self.assertIn('cam_manual: !autoCam', extras)
        self.assertIn("localStorage.removeItem('neonclipping-preset')", extras)

    def test_make_auto_checkbox_overrides_a_saved_preset(self):
        import app
        # The newest failed batch had a br preset plus the default-checked auto box. It must be treated as auto.
        manual_box = {'cam': {'x': .76, 'y': .68, 'w': .24, 'h': .32}, 'cam_manual': True}
        self.assertFalse(app.use_auto_facecam(manual_box))
        self.assertTrue(app.use_auto_facecam({**manual_box, 'cam_auto': True}))

    def test_make_status_reports_the_track_it_hands_to_export(self):
        script = (ROOT / 'app.py').read_text(encoding='utf-8')
        self.assertIn("'cam_track_points':len(fc.get('cam_track') or [])", script)

    def test_export_auto_redetects_after_a_stale_preset(self):
        script = (ROOT / 'app.py').read_text(encoding='utf-8')
        self.assertIn("if use_auto_facecam(b) and not b.get('cam_track'):", script)
        self.assertIn("b={**b,'cam':fc['cam'],'game':fc['game'],'cam_track':fc.get('cam_track')}", script)

    def test_full_frame_and_gameplay_layouts_keep_a_small_facecam(self):
        for name in ('fill', 'game'):
            spec = layouts.geometry(name, .32, 1080, 1920)
            self.assertEqual(len(spec['layers']), 2, name)
            self.assertEqual(spec['layers'][-1]['source'], 'cam', name)
            graph = layouts.render_graph(name, [(80, 20, 200, 150), (0, 20, 1000, 700)],
                                         .32, 1080, 1920,
                                         cam_track=[{'t': 0, 'x': 80, 'y': 20, 'w': 200, 'h': 150},
                                                    {'t': 4, 'x': 90, 'y': 30, 'w': 200, 'h': 150}],
                                         source_size=(1280, 720))
            self.assertIn('between(t,', graph, name)

    def test_find_facecam_replaces_a_restored_preset(self):
        extras = (ROOT / 'extras.js').read_text(encoding='utf-8')
        start = extras.index('camTrack = r.cam_track || null;')
        rect = extras.index('rect = { cam: { ...r.cam }', start)
        between = extras[start:rect]
        self.assertIn('rectEdited = true; rectAuto = true;', between)
        self.assertNotIn('if (rectEdited)', between)   # explicit Find must fix Export/Batch too, not only Make

    def test_saved_clip_reedit_preserves_cam_track(self):
        script = (ROOT / 'app.js').read_text(encoding='utf-8')
        self.assertIn('camTrack=s.cam_track||null', script)
        self.assertIn("'game','cam_track','caption_style'", script)
        import reedit
        self.assertIn('cam_track', reedit.CHANGE_KEYS)

    def test_facecam_preset_switches_to_a_facecam_layout(self):
        script = (ROOT / 'app.js').read_text(encoding='utf-8')
        self.assertIn("document.querySelector('[data-layout=stack]')?.click();", script)
        self.assertIn("$('height-control').hidden=layout==='blur';", script)

    def test_facecam_slot_fills_the_bars_without_cropping_the_face(self):
        rects = [(100, 20, 200, 150), (0, 0, 1000, 700)]
        graph = layouts.render_graph('stack', rects, .32, 1080, 1920)
        self.assertNotIn('force_original_aspect_ratio=decrease', graph)
        self.assertIn('force_original_aspect_ratio=increase', graph)   # gameplay still fills
        self.assertNotIn('boxblur', graph)
        self.assertNotIn('(ow-iw)/2:(oh-ih)/2:black', graph)
        # Opt-in legacy fill keeps the complete webcam frame with soft side bars.
        blurred = layouts.render_graph('stack', rects, .32, 1080, 1920, cam_fill='blur')
        self.assertIn('force_original_aspect_ratio=decrease', blurred)
        self.assertIn('boxblur=12:4', blurred)


if __name__ == '__main__':
    unittest.main()
