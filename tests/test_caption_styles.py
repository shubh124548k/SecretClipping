"""Targeted coverage for the five original motion caption styles (Phase 2)."""
import copy
import inspect
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import captions
import storage

ROOT = Path(__file__).resolve().parent.parent


def mixed_words():
    return [
        {'start': 0.10, 'end': 0.42, 'text': 'aaj'},
        {'start': 0.50, 'end': 0.88, 'text': 'hum'},
        {'start': 0.95, 'end': 1.35, 'text': 'GTA'},
        {'start': 1.42, 'end': 1.85, 'text': 'khelenge'},
        {'start': 1.92, 'end': 2.30, 'text': 'CPR'},
        {'start': 2.36, 'end': 2.70, 'text': 'dost'},
    ]


class OriginalStyles(unittest.TestCase):
    def render(self, words, style, anim='highlight', name='style'):
        with tempfile.TemporaryDirectory(dir=str(storage.TMP_ROOT)) as folder:
            folder = Path(folder)
            captions.write(words, style, folder, name, '', 1450, 300, 1080, 1920, anim)
            return ((folder / (name + '.ass')).read_text(encoding='utf-8'),
                    (folder / (name + '.srt')).read_text(encoding='utf-8'))

    def test_five_named_styles_are_the_only_canonical_choices(self):
        self.assertEqual(tuple(captions.CAPTION_STYLES),
                         ('pulse', 'flow', 'depth', 'wave', 'cinematic'))
        self.assertEqual(list(captions.STYLE_LABELS.values()),
                         ['Pulse Motion', 'Flow', 'Depth Strike', 'Sync Wave', 'Cinematic Motion'])
        self.assertEqual(len(set(captions.STYLE_LABELS.values())), 5)

    def test_every_style_and_animation_renders_valid_caption_output(self):
        for style in captions.CAPTION_STYLES:
            for anim in captions.ANIMS:
                ass, srt = self.render(mixed_words(), style, anim)
                self.assertIn('Dialogue:', ass, (style, anim))
                self.assertTrue(srt.strip(), (style, anim))
                bad = [c for c in ass if ord(c) < 32 and c not in '\n\t']
                self.assertFalse(bad, (style, anim, bad))
                self.assertNotIn('{t(', ass, (style, anim))  # ASS transform always follows a backslash

    def test_styles_have_distinct_visual_and_motion_signatures(self):
        colours, fonts = set(), set()
        for style in captions.CAPTION_STYLES:
            ass, _ = self.render(mixed_words()[:2], style)
            profile = captions.STYLES[style]
            colours.add(profile['active'])
            fonts.add(profile['font'])
            self.assertIn('Main,' + profile['font'] + ',', ass)
            self.assertIn(profile['active'], ass)
        self.assertEqual(len(colours), 5)
        self.assertGreater(len(fonts), 1)
        pulse, _ = self.render(mixed_words()[:2], 'pulse')
        flow, _ = self.render(mixed_words()[:2], 'flow')
        depth, _ = self.render(mixed_words()[:2], 'depth')
        wave, _ = self.render(mixed_words()[:2], 'wave')
        cinema, _ = self.render(mixed_words(), 'cinematic')
        self.assertIn(r'\fscx112', pulse)
        self.assertIn(r'\fscx102', flow)
        self.assertIn(r'\fscx116', depth)
        self.assertIn(r'\fscx103', wave)          # second, softer wave crest
        self.assertIn(r'\N', cinema)              # balanced two-line layout
        self.assertIn(r'\fad(140,100)', cinema)   # slow cinematic reveal

    def test_empty_short_and_one_word_captions_are_safe(self):
        ass, srt = self.render([], 'pulse')
        self.assertNotIn('Dialogue:', ass)
        self.assertEqual(srt, '')
        for style in captions.CAPTION_STYLES:
            ass, srt = self.render([{'start': 0.0, 'end': 0.4, 'text': 'one'}], style)
            self.assertEqual(len([l for l in ass.splitlines() if l.startswith('Dialogue:')]), 1)
            self.assertIn('one', srt.lower())
            short, _ = self.render([{'start': 0.01, 'end': 0.02, 'text': 'tiny'}], style)
            self.assertNotIn('NaN', short)

    def test_mixed_hindi_english_roman_hinglish_and_english_are_preserved(self):
        mixed = [{'start': i * 0.5, 'end': i * 0.5 + 0.4, 'text': text}
                 for i, text in enumerate(('नमस्ते', 'GTA', 'दोस्त', 'CPR'))]
        ass, srt = self.render(mixed, 'flow')
        for token in ('नमस्ते', 'GTA', 'दोस्त', 'CPR'):
            self.assertIn(token, ass + srt, token)
        roman = [{'start': i * 0.5, 'end': i * 0.5 + 0.4, 'text': text}
                 for i, text in enumerate(('jo', 'GTA', 'khelenge', 'after'))]
        ass, _ = self.render(roman, 'wave')
        lowered = ass.lower()
        for token in ('jo', 'gta', 'khelenge', 'after'):
            self.assertIn(token, lowered, token)

    def test_rendering_does_not_mutate_words_or_timestamps(self):
        words = mixed_words()
        before = copy.deepcopy(words)
        for style in captions.CAPTION_STYLES:
            self.render(words, style)
            self.assertEqual(words, before)

    def test_invalid_intervals_are_ignored_without_shifting_valid_words(self):
        words = [
            {'start': -1.0, 'end': 0.2, 'text': 'negative'},
            {'start': 0.5, 'end': 0.4, 'text': 'backward'},
            {'start': float('nan'), 'end': 1.0, 'text': 'nan'},
            {'start': 0.6, 'end': 1.0, 'text': 'good'},
        ]
        ass, srt = self.render(words, 'pulse')
        self.assertNotIn('NEGATIVE', ass)
        self.assertNotIn('BACKWARD', ass)
        self.assertNotIn('NAN', ass)
        self.assertIn('GOOD', ass)
        self.assertIn(captions.stamp(0.6, True), ass)
        self.assertIn('00:00:00,600 --> 00:00:01,000', srt)

    def test_legacy_saved_presets_map_to_replacements(self):
        self.assertEqual(captions.resolve_style('gta'), 'pulse')
        self.assertEqual(captions.resolve_style('bold'), 'depth')
        self.assertEqual(captions.resolve_style('hormozi'), 'pulse')
        self.assertEqual(captions.resolve_style('mrbeast'), 'depth')
        self.assertEqual(captions.resolve_style('clean'), 'flow')
        self.assertEqual(captions.resolve_style('karaoke'), 'flow')
        self.assertEqual(captions.resolve_style('unknown'), captions.DEFAULT_CAPTION_STYLE)
        for legacy in captions.LEGACY_STYLES:
            ass, srt = self.render(mixed_words()[:2], legacy)
            self.assertTrue(ass.startswith('[Script Info]'))
            self.assertTrue(srt.strip())


class Integration(unittest.TestCase):
    def test_ui_exposes_exactly_the_five_new_choices(self):
        html = (ROOT / 'index.html').read_text(encoding='utf-8')
        mobile = (ROOT / 'mobile.html').read_text(encoding='utf-8')
        script = (ROOT / 'app.js').read_text(encoding='utf-8')
        for key, label in captions.STYLE_LABELS.items():
            self.assertIn(f'data-style="{key}"', html)
            self.assertIn(f'>{label}<', html)
            self.assertIn(f'<option value="{key}">{label}</option>', mobile)
        for old in ('gta', 'bold', 'hormozi', 'mrbeast', 'clean'):
            self.assertNotIn(f'data-style="{old}"', html)
            self.assertNotIn(f'<option value="{old}">', mobile)
        self.assertIn("style='pulse'", script)
        self.assertIn('CAPTION_ALIASES', script)
        self.assertIn('CAPTION_LOOKS', script)

    def test_export_and_reedit_validation_use_the_shared_style_set(self):
        import app as application
        self.assertIn('VALID_STYLES', inspect.getsource(application.export))
        self.assertIn('VALID_STYLES', (ROOT / 'reedit.py').read_text(encoding='utf-8'))
        self.assertTrue(captions.VALID_STYLES >= set(captions.CAPTION_STYLES))
        self.assertTrue(set(captions.LEGACY_STYLES) <= captions.VALID_STYLES)

    def test_export_endpoint_accepts_every_style_and_rejects_unknown_values(self):
        import app as application
        from fastapi import HTTPException

        class NoThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        meta = {'w': 1920, 'h': 1080, 'duration': 10.0}
        body = {'id': 'verify', 'start': 0.0, 'end': 4.0, 'layout': 'blur', 'captions': False,
                'aspect': 'vertical', 'resolution': 1080, 'top': 0.32, 'caption_y': 1450,
                'cam': {'x': 0.02, 'y': 0.02, 'w': 0.22, 'h': 0.3},
                'game': {'x': 0.28, 'y': 0.02, 'w': 0.7, 'h': 0.96}}
        with patch.object(application, 'source_range', return_value=('verify', Path('verify.mp4'), meta, 0.0, 4.0)), \
             patch.object(application.threading, 'Thread', NoThread):
            for style in captions.CAPTION_STYLES:
                result = application.export({**body, 'caption_style': style})
                self.assertIn('job', result, style)
                application.state.pop(result['job'], None)
            with self.assertRaises(HTTPException):
                application.export({**body, 'caption_style': 'zzz'})


if __name__ == '__main__':
    unittest.main()
