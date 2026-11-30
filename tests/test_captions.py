import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
import captions

def words(text,step=.45):
    return [{'start':.3+i*step,'end':.7+i*step,'text':w} for i,w in enumerate(text.split())]

class GroupWords(unittest.TestCase):
    def test_every_word_exactly_once_in_order(self):
        for text in ('this is a caption test oh my god look at that chase','a b c d e','one','a b c d e f g h i j k l m n o p q r s t',
                     'this is a caption test oh my god look at that chase now'):
            for mc in (10,12,15,17,24,40):
                got=[w['text'] for g in captions.group_words(words(text),max_chars=mc) for w in g]
                self.assertEqual(got,text.split(),(text,mc))
    def test_groups_are_at_most_four_words(self):
        for mc in (12,17,24):
            for g in captions.group_words(words('a b c d e f g h i j k l m n o p'),max_chars=mc):
                self.assertLessEqual(len(g),5)    # 4 + the merged lone word rule never exceeds 5 here
    def test_random_streams(self):
        import random
        random.seed(7)
        for _ in range(500):
            n=random.randint(1,40);t=0;ws=[]
            for i in range(n):
                t+=random.choice((.2,.4,.9,1.4));ws.append({'start':t,'end':t+.3,'text':random.choice(('hi','okay.','what','YES!','no,','chase','a'))+''})
            got=[w['text'] for g in captions.group_words(ws,max_chars=random.choice((12,17,24))) for w in g]
            self.assertEqual(got,[w['text'] for w in ws])



class Cleanup(unittest.TestCase):
    def test_fold_accents_and_junk(self):
        self.assertEqual(captions.ascii_fold('nósga'),'nosga')
        self.assertEqual(captions.ascii_fold('função'),'funcao')
        self.assertEqual(captions.ascii_fold('mera dost kamjor hai'),'mera dost kamjor hai')
        self.assertEqual(captions.ascii_fold('okال'),'ok')
    def test_repeat_loops_are_cut(self):
        ws=[{'start':i,'end':i+.4,'text':t} for i,t in enumerate('mein chal chal chal chal chal chal chal sach'.split())]
        self.assertEqual([w['text'] for w in captions.collapse_repeats(ws)],['mein','chal','chal','chal','sach'])
    def test_three_repeats_stay(self):
        ws=[{'start':i,'end':i+.4,'text':t} for i,t in enumerate('bhaag bhaag bhaag ruko'.split())]
        self.assertEqual([w['text'] for w in captions.collapse_repeats(ws)],['bhaag','bhaag','bhaag','ruko'])
    def test_punctuation_does_not_hide_a_loop(self):
        ws=[{'start':i,'end':i+.4,'text':t} for i,t in enumerate('ha. ha, ha ha! ha'.split())]
        self.assertEqual(len(captions.collapse_repeats(ws)),3)


class AutoHinglish(unittest.TestCase):
    """Auto mode must honour the UI promise without touching Whisper's word timings."""

    def transcribe(self, raw, language, detected, duration=2.0):
        import storage
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        class FakeModel:
            def transcribe(self, audio, **kwargs):
                segments=[SimpleNamespace(words=[SimpleNamespace(word=t,start=s,end=e) for t,s,e in raw])]
                return segments, SimpleNamespace(language=detected)

        with tempfile.TemporaryDirectory(dir=str(storage.TMP_ROOT)) as folder:
            data=Path(folder)
            with patch.dict(sys.modules,{'faster_whisper':SimpleNamespace(WhisperModel=object)}), \
                 patch.object(captions,'_turbo_spec',return_value='test-model'), \
                 patch.object(captions,'_load',return_value=FakeModel()), \
                 patch.object(captions,'MODELS',{}), \
                 patch.object(captions.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
                result=captions.transcribe(data/'clip.mp4',0.0,duration,data,language=language)
                return result, list(data.glob('*.words.json'))

    def test_auto_detected_hindi_becomes_roman_hinglish_with_same_times(self):
        raw=[('नमस्ते',0.10,0.50),('GTA,',0.60,0.90),('खेलेगा',1.00,1.40)]
        result,data=self.transcribe(raw,None,'hi')
        texts=[w['text'] for w in result['words']]
        self.assertFalse(any('\u0900'<=c<='\u097f' for text in texts for c in text),texts)
        self.assertEqual(texts[1],'GTA,')                    # English/gaming token is not transliterated
        self.assertEqual([(w['start'],w['end']) for w in result['words']],[(s,e) for _,s,e in raw])
        self.assertEqual(result['language'],'hi')
        self.assertIn('clip-0.00-2.00-auto-test-model-v4.words.json',[p.name for p in data])

    def test_auto_detected_english_stays_english_with_same_times(self):
        raw=[('This',0.0,0.2),('is',0.3,0.5),('fine',0.6,0.9)]
        result,_=self.transcribe(raw,None,'en')
        self.assertEqual([w['text'] for w in result['words']],['This','is','fine'])
        self.assertEqual([(w['start'],w['end']) for w in result['words']],[(s,e) for _,s,e in raw])

    def test_explicit_hindi_keeps_devanagari(self):
        raw=[('नमस्ते',0.1,0.5),('दोस्त',0.6,0.9)]
        result,_=self.transcribe(raw,'hi','hi')
        self.assertEqual([w['text'] for w in result['words']],['नमस्ते','दोस्त'])
        self.assertEqual([(w['start'],w['end']) for w in result['words']],[(s,e) for _,s,e in raw])

    def test_invalid_intervals_are_not_emitted(self):
        raw=[('ok',-0.2,0.3),('bad',0.4,0.3),('good',0.5,0.8)]
        result,_=self.transcribe(raw,None,'en')
        words=result['words']
        self.assertEqual([w['text'] for w in words],['ok','good'])
        self.assertTrue(all(0<=w['start']<w['end']<=2.0 for w in words),words)
        self.assertLessEqual(words[0]['end'],words[1]['start'])


class Anims(unittest.TestCase):
    def render(self, anim, style='gta'):
        import tempfile
        from pathlib import Path
        W = words('this is a caption test oh my god')
        with tempfile.TemporaryDirectory() as d:
            captions.write(W, style, Path(d), 'x', '', 1450, 300, 1080, 1920, anim)
            text = (Path(d) / 'x.ass').read_text(encoding='utf-8')
        return [l for l in text.split(chr(10)) if l.startswith('Dialogue: 1')], text

    def test_no_control_characters_in_any_animation(self):
        for anim in captions.ANIMS:
            for style in ('gta', 'bold', 'clean', 'hormozi', 'mrbeast'):
                ev, text = self.render(anim, style)
                self.assertTrue(ev, (anim, style))
                self.assertFalse([c for c in text if ord(c) < 32 and c not in chr(10) + chr(9)], (anim, style))

    def test_one_by_one_shows_a_single_word(self):
        ev, _ = self.render('one_by_one')
        self.assertEqual(len(ev), 8)
        for l in ev:
            body = l.split(',,')[-1]
            plain = ''.join(part.split('}')[-1] for part in body.split('{') if part)
            self.assertEqual(len(plain.split()), 1, l)

    def test_build_up_grows_to_the_full_line(self):
        ev, _ = self.render('build_up')
        def plain(l):
            body = l.split(',,')[-1]
            return ''.join(part.split('}')[-1] for part in body.split('{') if part).split()
        counts = [len(plain(l)) for l in ev]
        self.assertEqual(counts[:4], [1, 2, 3, 4])
        self.assertEqual(counts[4:], [1, 2, 3, 4])

    def test_full_line_is_one_event_per_group(self):
        ev, _ = self.render('full_line')
        self.assertEqual(len(ev), 2)

    def test_highlight_is_one_layer_per_group(self):
        ev, text = self.render('highlight')
        self.assertEqual(len(ev), 2)
        self.assertTrue(all(r'\t(' in line for line in ev))       # karaoke colour changes stay inside the one layer
        for line in ev:
            body = line.split(',,')[-1]
            plain = ''.join(part.split('}')[-1] for part in body.split('{') if part)
            self.assertEqual(len(plain.split()), 4)

    def test_pop_in_line_is_one_layer_per_group(self):
        ev, _ = self.render('pop_in_line')
        self.assertEqual(len(ev), 2)

    def test_events_never_overlap(self):
        def stamp(value):
            h, m, rest = value.split(':')
            s, cs = rest.split('.')
            return int(h) * 3600 + int(m) * 60 + int(s) + int(cs) / 100
        for anim in captions.ANIMS:
            ev, _ = self.render(anim)
            spans = [(stamp(line.split(',')[1]), stamp(line.split(',')[2])) for line in ev]
            spans.sort()
            for (_, end), (start, _) in zip(spans, spans[1:]):
                self.assertLessEqual(end, start + 0.001, (anim, spans))

class Nukta(unittest.TestCase):
    def test_youtube_precomposed_nukta_letters(self):
        import translit
        got = [translit.to_hinglish(w) for w in ('कपड़े', 'पड़ेगा', 'थोड़ा', 'थोड़ा')]
        self.assertEqual(got, ['kapde', 'padega', 'thoda', 'thoda'])


class SpokenWordFidelity(unittest.TestCase):
    """Romanization must follow the spoken word: exact English loans, natural Hinglish, untouched Latin speech."""

    def test_devanagari_english_loanwords_keep_their_english_words(self):
        import translit
        cases = {
            'नमस्ते': 'namaste', 'शुरू': 'shuru',
            'गेमप्ले': 'gameplay', 'क्लिपिंग': 'clipping', 'गेमिंग': 'gaming',
            'क्लिप': 'clip', 'स्ट्रीम': 'stream', 'लाइव': 'live', 'चैट': 'chat',
            'कैप्शन': 'caption', 'सबटाइटल': 'subtitle', 'ऑडियो': 'audio', 'फ़ोन': 'phone',
        }
        for devanagari, expected in cases.items():
            with self.subTest(word=devanagari):
                self.assertEqual(translit.to_hinglish(devanagari), expected)

    def test_mixed_hindi_english_sentence_keeps_exact_words_and_times(self):
        raw = [
            ('नमस्ते', 0.10, 0.40), ('GTA', 0.45, 0.70), ('गेमप्ले', 0.75, 1.10),
            ('चलो', 1.15, 1.40), ('शुरू', 1.45, 1.70), ('करते', 1.75, 2.00),
            ('हैं', 2.05, 2.30),
        ]
        result, _ = AutoHinglish().transcribe(raw, None, 'hi', duration=2.5)
        self.assertEqual(
            [w['text'] for w in result['words']],
            ['namaste', 'GTA', 'gameplay', 'chalo', 'shuru', 'karte', 'hain'],
        )
        self.assertEqual(
            [(w['start'], w['end']) for w in result['words']],
            [(start, end) for _, start, end in raw],
        )

    def test_already_latin_words_are_not_ascii_folded_in_auto_hindi(self):
        raw = [('Café', 0.00, 0.30), ('नमस्ते', 0.35, 0.70)]
        result, _ = AutoHinglish().transcribe(raw, None, 'hi', duration=1.0)
        self.assertEqual([w['text'] for w in result['words']], ['Café', 'namaste'])

    def test_english_speech_stays_english_with_original_spelling(self):
        raw = [('Café', 0.00, 0.30), ('GTA', 0.35, 0.70)]
        result, _ = AutoHinglish().transcribe(raw, None, 'en', duration=1.0)
        self.assertEqual([w['text'] for w in result['words']], ['Café', 'GTA'])
        self.assertEqual(result['language'], 'en')

    def test_cache_key_and_timestamp_precision_are_unchanged(self):
        raw = [('नमस्ते', 0.10, 0.50), ('GTA,', 0.60, 0.90), ('खेलेगा', 1.00, 1.40)]
        result, data = AutoHinglish().transcribe(raw, None, 'hi')
        self.assertIn('clip-0.00-2.00-auto-test-model-v4.words.json', [p.name for p in data])
        self.assertEqual(
            [(w['start'], w['end']) for w in result['words']],
            [(start, end) for _, start, end in raw],
        )
        self.assertEqual([w['text'] for w in result['words']], ['namaste', 'GTA,', 'khelega'])


if __name__ == '__main__':
    unittest.main()
