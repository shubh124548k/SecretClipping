"""Targeted regressions for the two final visual fixes."""
from pathlib import Path
import tempfile
import unittest

import app
import captions
import layouts

ROOT = Path(__file__).resolve().parents[1]
# The verified real-livestream facecam box, in source pixels.
CAM = (155, 648, 334, 350)
GAME = (489, 0, 1430, 1080)
TRACK = [{'t': 0, 'x': CAM[0], 'y': CAM[1], 'w': CAM[2], 'h': CAM[3]},
         {'t': 4, 'x': CAM[0], 'y': CAM[1], 'w': CAM[2], 'h': CAM[3]}]


class FacecamSideBars(unittest.TestCase):
    def test_every_layout_fills_the_facecam_slot_without_black_letterboxing(self):
        for name, _, _ in layouts.CATALOG:
            graph = layouts.render_graph(name, [CAM, GAME], top=.32, cam_track=TRACK,
                                         source_size=(1920, 1080))
            with self.subTest(layout=name):
                self.assertNotIn('(ow-iw)/2:(oh-ih)/2:black', graph)
                if name == 'blur':
                    self.assertIn('split=2[b][f]', graph)
                    self.assertIn('boxblur=8:2', graph)
                    continue
                # The default facecam slot is a sharp cover-crop: no blur, no
                # letterbox overlay and no duplicate sharp/blur split.
                self.assertNotIn('boxblur', graph)
                self.assertNotIn('cam_bg', graph)
                self.assertNotIn('cam_fg', graph)
                self.assertNotIn('overlay=(W-w)/2:(H-h)/2', graph)
                self.assertIn('force_original_aspect_ratio=increase:flags=lanczos', graph)
                self.assertIn('crop=', graph)
                # The deliberate legacy side-fill remains explicitly selectable.
                blurred = layouts.render_graph(name, [CAM, GAME], top=.32, cam_track=TRACK,
                                               source_size=(1920, 1080), cam_fill='blur')
                self.assertIn('split=2[cam_bg1][cam_fg1]', blurred)
                self.assertIn('boxblur=12:4', blurred)
                self.assertIn('force_original_aspect_ratio=decrease:flags=lanczos', blurred)
                self.assertIn('overlay=(W-w)/2:(H-h)/2:shortest=1', blurred)

    def test_facecam_still_keeps_effects_and_circle_mask(self):
        graph = layouts.render_graph('circle', [CAM, GAME], cam_fx='eq=contrast=1.1',
                                     cam_track=TRACK, source_size=(1920, 1080))
        self.assertIn('eq=contrast=1.1', graph)
        self.assertIn("a='if(lte(pow(X-W/2,2)", graph)


class GameplayBarTrim(unittest.TestCase):
    def test_detects_baked_in_top_and_bottom_bars(self):
        import numpy as np
        frame=np.full((1080,1920,3),80,dtype=np.uint8)
        frame[:100,:,:]=0
        frame[976:,:,:]=0
        self.assertEqual(app.gameplay_dark_bar_runs(frame,438,1481),(100,104))

    def test_dark_scene_is_not_mistaken_for_a_bar(self):
        import numpy as np
        frame=np.full((1080,1920,3),20,dtype=np.uint8)
        self.assertEqual(app.gameplay_dark_bar_runs(frame,0,1920),(0,0))

    def test_only_full_height_auto_strip_is_adjusted(self):
        partial=(0,100,1481,900)
        self.assertEqual(app.trim_auto_gameplay_bars('unused',{'h':1080},partial,0,10),partial)


class OpeningText(unittest.TestCase):
    def test_generated_hook_is_not_burned_in_without_an_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            captions.write([], 'gta', path, 'auto', 'GENERATED OPENING LINE',
                           width=1080, height=1920)
            text = (path / 'auto.ass').read_text(encoding='utf-8')
            self.assertNotIn('Dialogue: 2,', text)
            self.assertNotIn('Dialogue: 3,', text)
            self.assertNotIn('GENERATED OPENING LINE', text)

    def test_manually_enabled_hook_still_renders(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            captions.write([], 'gta', path, 'manual', 'MY OWN OPENING',
                           width=1080, height=1920, appearance={'hook_enabled': True})
            text = (path / 'manual.ass').read_text(encoding='utf-8')
            self.assertIn('Dialogue: 3,', text)
            self.assertIn('MY OWN OPENING', text)

    def test_ui_keeps_manual_hooks_but_never_reburns_loaded_generated_hooks(self):
        script = (ROOT / 'app.js').read_text(encoding='utf-8')
        self.assertIn("hook_enabled:!!$('hook').value.trim()&&(hookEdited||!editingClip)", script)
        self.assertIn("$('hook').addEventListener('input',()=>{hookEdited=true;})", script)
        self.assertIn("hookEdited=false;", script)
        app = (ROOT / 'app.py').read_text(encoding='utf-8')
        self.assertIn("'hook':'','suggested_hook':", app)


if __name__ == '__main__':
    unittest.main()
