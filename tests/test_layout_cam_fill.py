"""Focused draft tests for the vertical top-facecam layout fix.

Run from the draft root:
    python -m unittest discover -s tests -p "test_layout*.py" -v

These tests exercise the patched draft copies in this directory, not the
authoritative source. No network, model, GPU or ffmpeg run is required here;
the decoded-frame check lives in verify_decoded_frames.py.
"""
import ast
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from layouts import (CAM_FILLS, CATALOG, geometry, output_settings,
                     render_graph, text_positions, valid_cam_fill)

ASPECTS = ('vertical', 'square', 'portrait', 'landscape', 'threefour')
RESOLUTIONS = (720, 1080)
TOPS = (.2, .25, .275, .32, .33, .333, .37, .4, .417, .45, .5)
RECTS = [(288, 0, 288, 216), (0, 270, 960, 270)]


def nearest_even(value):
    """Independent reference implementation: nearest integer, half-up, then even."""
    n = int(math.floor(float(value) + .5))
    return n + n % 2


class StackPanelGeometry(unittest.TestCase):
    def test_stack_bottom_round_to_even_and_stay_adjacent(self):
        changed_from_floor = 0
        for aspect in ASPECTS:
            for resolution in RESOLUTIONS:
                width, height, _ = output_settings({'aspect': aspect, 'resolution': resolution})
                self.assertEqual(width % 2, 0)
                self.assertEqual(height % 2, 0)
                for top in TOPS:
                    expected = nearest_even(top * height)
                    self.assertLess(expected, height + 2)
                    self.assertGreater(expected, 0)

                    stack = geometry('stack', top, width, height)
                    game, cam = stack['layers']
                    self.assertEqual(game['source'], 'game')
                    self.assertEqual(cam['source'], 'cam')
                    self.assertEqual(cam['h'] % 2, 0)
                    self.assertEqual(cam['h'], expected)
                    self.assertEqual(cam['y'], 0)
                    self.assertEqual(game['y'], cam['h'])
                    self.assertEqual(cam['h'] + game['h'], height)
                    self.assertEqual(game['h'] % 2, 0)

                    bottom = geometry('bottom', top, width, height)
                    game, cam = bottom['layers']
                    self.assertEqual(game['source'], 'game')
                    self.assertEqual(cam['source'], 'cam')
                    self.assertEqual(cam['h'] % 2, 0)
                    self.assertEqual(cam['h'], expected)
                    self.assertEqual(game['y'], 0)
                    self.assertEqual(cam['y'], game['h'])
                    self.assertEqual(game['h'] + cam['h'], height)

                    if expected != int(top * height) // 2 * 2:
                        changed_from_floor += 1
        self.assertGreater(changed_from_floor, 0,
                           'At least one tested panel height must differ from the old floor behaviour.')

    def test_vertical_1080_default_panel_is_not_floored(self):
        width, height, _ = output_settings({'aspect': 'vertical', 'resolution': 1080})
        self.assertEqual((width, height), (1080, 1920))
        # 0.275 * 1080 = 297: the old floor-to-even produced 296, the new nearest-even is 298.
        for top in TOPS:
            cam = next(layer for layer in geometry('stack', top, width, height)['layers']
                       if layer['source'] == 'cam')
            self.assertEqual(cam['h'], nearest_even(top * height))
        self.assertEqual(nearest_even(.275 * 1080), 298)
        self.assertEqual(int(.275 * 1080) // 2 * 2, 296)


class AllLayouts(unittest.TestCase):
    def test_all_eleven_layouts_valid_bounded_at_every_aspect_and_resolution(self):
        self.assertEqual(len(CATALOG), 11)
        self.assertEqual({name for name, _, _ in CATALOG}, {
            'stack', 'bottom', 'blur', 'fill', 'game', 'pip_tl', 'pip_tr',
            'pip_bl', 'pip_br', 'circle', 'side'})
        for aspect in ASPECTS:
            for resolution in RESOLUTIONS:
                width, height, _ = output_settings({'aspect': aspect, 'resolution': resolution})
                for name, _, _ in CATALOG:
                    for top in (.2, .32, .5):
                        spec = geometry(name, top, width, height)
                        self.assertIn(spec['mode'], ('blur', 'layers'))
                        self.assertEqual(spec['width'], width)
                        self.assertEqual(spec['height'], height)
                        if spec['mode'] == 'blur':
                            self.assertEqual(spec['layers'], [])
                            continue
                        self.assertTrue(spec['layers'])
                        for layer in spec['layers']:
                            self.assertIn(layer['source'], ('cam', 'game', 'full'))
                            self.assertGreater(layer['w'], 0)
                            self.assertGreater(layer['h'], 0)
                            self.assertEqual(layer['w'] % 2, 0)
                            self.assertEqual(layer['h'] % 2, 0)
                            self.assertGreaterEqual(layer['x'], 0)
                            self.assertGreaterEqual(layer['y'], 0)
                            self.assertLessEqual(layer['x'] + layer['w'], width)
                            self.assertLessEqual(layer['y'] + layer['h'], height)
                        graph = render_graph(name, RECTS, top, width, height)
                        self.assertTrue(graph)
                        self.assertIn('[base]', graph)

    def test_text_positions_stay_in_bounds_for_all_layouts_and_formats(self):
        for aspect in ASPECTS:
            for resolution in RESOLUTIONS:
                width, height, _ = output_settings({'aspect': aspect, 'resolution': resolution})
                for name, _, _ in CATALOG:
                    for top in TOPS:
                        for caption_y in (1450, 900, 1700):
                            position = text_positions(name, top, caption_y, width, height)
                            self.assertEqual(set(position), {'hook_y', 'caption_y'})
                            for key, value in position.items():
                                self.assertIsInstance(value, int)
                                self.assertGreaterEqual(value, 0, (aspect, name, top, key))
                                self.assertLessEqual(value, height, (aspect, name, top, key))


class FacecamFill(unittest.TestCase):
    def test_default_cover_has_no_boxblur_and_optin_blur_still_has_it(self):
        default_graph = render_graph('stack', RECTS, width=1080, height=1920)
        self.assertNotIn('boxblur', default_graph)
        self.assertNotIn('cam_bg', default_graph)
        self.assertNotIn('cam_fg', default_graph)
        self.assertNotIn('overlay=(W-w)/2:(H-h)/2', default_graph)
        self.assertIn('force_original_aspect_ratio=increase', default_graph)
        self.assertIn('crop=', default_graph)

        blurred_graph = render_graph('stack', RECTS, width=1080, height=1920, cam_fill='blur')
        self.assertIn('boxblur=12:4', blurred_graph)
        self.assertIn('[cam_bg1]', blurred_graph)
        self.assertIn('[cam_fg1]', blurred_graph)
        self.assertIn('overlay=(W-w)/2:(H-h)/2:shortest=1', blurred_graph)

        # A bottom-panel cam keeps the same fill behaviour.
        self.assertNotIn('boxblur', render_graph('bottom', RECTS, width=1080, height=1920))
        self.assertIn('boxblur=12:4', render_graph('bottom', RECTS, width=1080, height=1920, cam_fill='blur'))

    def test_non_cam_layers_remain_cover_cropped(self):
        graph = render_graph('game', RECTS, width=1080, height=1920)
        self.assertIn('force_original_aspect_ratio=increase', graph)
        self.assertIn('crop=960:270:0:270', graph)
        self.assertNotIn('force_original_aspect_ratio=decrease', graph)
        self.assertNotIn('boxblur', graph)

    def test_deliberate_blur_layout_is_separate_and_still_selectable(self):
        self.assertIn('blur', {name for name, _, _ in CATALOG})
        spec = geometry('blur', .32, 1080, 1920)
        self.assertEqual(spec['mode'], 'blur')
        self.assertEqual(spec['layers'], [])
        graph = render_graph('blur', RECTS, width=1080, height=1920)
        self.assertIn('split=2[b][f]', graph)
        self.assertIn('boxblur=8:2', graph)
        self.assertIn('overlay=(W-w)/2:(H-h)/2', graph)
        self.assertIn('setsar=1[base]', graph)
        # The separate layout is unaffected by the cam-slot fill choice.
        self.assertEqual(graph, render_graph('blur', RECTS, width=1080, height=1920, cam_fill='blur'))

    def test_cam_fill_is_validated(self):
        self.assertEqual(CAM_FILLS, ('cover', 'blur'))
        for value in ('cover', 'blur'):
            self.assertEqual(valid_cam_fill(value), value)
            self.assertTrue(render_graph('stack', RECTS, cam_fill=value))
        for value in ('bogus', '', None, 1, [], 'Cover'):
            with self.assertRaises(ValueError):
                valid_cam_fill(value)
            with self.assertRaises(ValueError):
                render_graph('stack', RECTS, cam_fill=value)


class DraftWiring(unittest.TestCase):
    def test_reedit_change_keys_allow_cam_fill(self):
        source = (ROOT / 'reedit.py').read_text(encoding='utf-8')
        allowed = set()
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == 'CHANGE_KEYS'
                    for target in node.targets):
                if isinstance(node.value, ast.Set):
                    allowed |= {element.value for element in node.value.elts
                                if isinstance(element, ast.Constant)}
        self.assertIn('cam_fill', allowed)


if __name__ == '__main__':
    unittest.main()
