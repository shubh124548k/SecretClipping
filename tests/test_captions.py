import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
import captions
import translit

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
    def test_devanagari_sentence_end_does_not_hide_a_loop(self):
        ws=[{'start':i,'end':i+.4,'text':t} for i,t in enumerate('ha। ha, ha ha। ha'.split())]
        self.assertEqual(len(captions.collapse_repeats(ws)),3)
    def test_spaced_repeats_are_real_commentary_not_a_loop(self):
        ws=[{'start':i*2,'end':i*2+.4,'text':'bhaag'} for i in range(5)]
        self.assertEqual(len(captions.collapse_repeats(ws)),5)


class AutoHinglish(unittest.TestCase):
    """Auto mode must honour the UI promise without touching Whisper's word timings."""

    def transcribe(self, raw, language, detected, duration=2.0, start=0.0, calls=None, ffmpeg_calls=None, best_calls=None):
        import storage
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        class FakeModel:
            def transcribe(self, audio, **kwargs):
                if calls is not None:calls.append(kwargs)
                segments=[SimpleNamespace(words=[SimpleNamespace(word=t,start=s,end=e) for t,s,e in raw])]
                return segments, SimpleNamespace(language=detected)

        def fake_run(command, *args, **kwargs):
            if ffmpeg_calls is not None:ffmpeg_calls.append(command)
            return SimpleNamespace(returncode=0)

        def note_best():
            if best_calls is not None:best_calls.append(language)
            return ''
        with tempfile.TemporaryDirectory(dir=str(storage.TMP_ROOT)) as folder:
            data=Path(folder)
            with patch.dict(sys.modules,{'faster_whisper':SimpleNamespace(WhisperModel=object)}), \
                 patch.object(captions,'_turbo_spec',return_value='test-model'), \
                 patch.object(captions,'_best_hindi',side_effect=note_best), \
                 patch.object(captions,'_load',return_value=FakeModel()), \
                 patch.object(captions,'MODELS',{}), \
                 patch.object(captions.subprocess,'run',side_effect=fake_run):
                result=captions.transcribe(data/'clip.mp4',start,start+duration,data,language=language)
                return result, list(data.glob('*.words.json'))

    def test_auto_detected_hindi_becomes_roman_hinglish_with_same_times(self):
        raw=[('नमस्ते',0.10,0.50),('GTA,',0.60,0.90),('खेलेगा',1.00,1.40)]
        result,data=self.transcribe(raw,None,'hi')
        texts=[w['text'] for w in result['words']]
        self.assertFalse(any('\u0900'<=c<='\u097f' for text in texts for c in text),texts)
        self.assertEqual(texts[1],'GTA,')                    # English/gaming token is not transliterated
        self.assertEqual([(w['start'],w['end']) for w in result['words']],[(s,e) for _,s,e in raw])
        self.assertEqual(result['language'],'hi')
        self.assertIn('clip-0.00-2.00-auto-test-model-v5.words.json',[p.name for p in data])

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


class SubtitleRegressions(unittest.TestCase):
    """Root-cause regressions: prompt/script mapping, context padding, supplied-word script and Devanagari rendering."""

    def test_hinglish_uses_roman_prompt_with_hindi_acoustic_language(self):
        calls=[]
        result,_=AutoHinglish().transcribe([('नमस्ते',0.1,0.5)],'hinglish','hi',duration=1.0,calls=calls)
        self.assertEqual(calls[0]['initial_prompt'],captions.ROMAN_PROMPT)
        self.assertEqual(calls[0]['language'],'hi')
        self.assertEqual([w['text'] for w in result['words']],['namaste'])
        _,files=AutoHinglish().transcribe([('नमस्ते',0.1,0.5)],'hinglish','hi',duration=1.0)
        self.assertTrue(any(p.name.endswith('-v5-roman.words.json') for p in files),[p.name for p in files])

    def test_auto_uses_the_hindi_quality_gate(self):
        best_calls=[]
        AutoHinglish().transcribe([('This',0.0,0.2)],None,'en',duration=1.0,best_calls=best_calls)
        self.assertEqual(best_calls,[None])

    def test_local_model_choice_never_downloads(self):
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        class Forbidden:
            def __getattr__(self,name):raise AssertionError('model selection must not import a downloader')
        with tempfile.TemporaryDirectory(dir=str(__import__('storage').TMP_ROOT)) as folder:
            hub=Path(folder)/'hub';snap=hub/'models--Systran--faster-whisper-large-v3'/'snapshots'/'complete'
            snap.mkdir(parents=True)
            for name in captions.TURBO_FILES:(snap/name).write_bytes(b'x')
            with patch.object(captions.storage,'hf_hub_dir',return_value=hub), \
                 patch.object(captions,'large_v3',return_value=str(snap)), \
                 patch.dict(sys.modules,{'huggingface_hub':SimpleNamespace(snapshot_download=Forbidden())}):
                self.assertEqual(captions._turbo_spec(),str(snap))

    def test_explicit_hindi_keeps_devanagari_prompt(self):
        calls=[]
        result,_=AutoHinglish().transcribe([('नमस्ते',0.1,0.5)],'hi','hi',duration=1.0,calls=calls)
        self.assertEqual(calls[0]['initial_prompt'],captions.DEVA_PROMPT)
        self.assertEqual([w['text'] for w in result['words']],['नमस्ते'])

    def test_context_padding_keeps_requested_timestamps(self):
        ffmpeg_calls=[]
        raw=[('before',0.1,0.4),('hello',1.1,1.5),('world',2.4,2.8)]
        result,_=AutoHinglish().transcribe(raw,None,'en',duration=2.0,start=5.0,ffmpeg_calls=ffmpeg_calls)
        self.assertEqual([w['text'] for w in result['words']],['hello','world'])
        self.assertEqual([(w['start'],w['end']) for w in result['words']],[(0.1,0.5),(1.4,1.8)])
        self.assertEqual(result['duration'],2.0)
        command=ffmpeg_calls[0]
        self.assertEqual(command[command.index('-ss')+1],'4.0')
        self.assertEqual(command[command.index('-t')+1],'4.0')

    def test_supplied_words_normalization_preserves_latin_words_and_times(self):
        words=[{'start':0.0,'end':0.4,'text':'नमस्ते'},{'start':0.5,'end':0.8,'text':'Café'}]
        hinglish=captions.normalize_supplied_words(words,'hinglish')
        self.assertEqual([w['text'] for w in hinglish],['namaste','Café'])
        self.assertEqual([(w['start'],w['end']) for w in hinglish],[(0.0,0.4),(0.5,0.8)])
        self.assertEqual([w['text'] for w in words],['नमस्ते','Café'])
        self.assertEqual(captions.normalize_supplied_words(hinglish,'hinglish'),hinglish)
        self.assertEqual(captions.normalize_supplied_words(words,'hi'),words)
        self.assertEqual([w['text'] for w in captions.normalize_supplied_words(words,None)],['namaste','Café'])
        self.assertEqual(captions.normalize_supplied_words(words,'en'),words)

    def test_devanagari_words_get_installed_font_unless_overridden(self):
        import tempfile
        from pathlib import Path
        deva=[{'start':0.0,'end':0.5,'text':'नमस्ते'}]
        with tempfile.TemporaryDirectory(dir=str(__import__('storage').TMP_ROOT)) as folder:
            captions.write(deva,'flow',Path(folder),'default')
            default=(Path(folder)/'default.ass').read_text(encoding='utf-8')
            captions.write(deva,'flow',Path(folder),'custom',appearance={'caption_font':'Verdana'})
            custom=(Path(folder)/'custom.ass').read_text(encoding='utf-8')
        self.assertIn('Main,Nirmala UI,',default)
        self.assertIn('Main,Verdana,',custom)

    def test_display_width_ignores_matra_marks(self):
        self.assertEqual(captions.display_width('का'),2)
        self.assertEqual(captions.display_width('क'),2)
        self.assertEqual(captions.display_width('GTA'),3)

    def test_devanagari_numerals_survive_hinglish_romanisation(self):
        self.assertEqual(translit.to_hinglish('६'),'6')
        self.assertEqual(translit.to_hinglish('२०२६'),'2026')
        self.assertEqual(captions.normalize_supplied_words(
            [{'start':0.0,'end':0.4,'text':'२०२६'}],'hinglish'
        )[0]['text'],'2026')

    def test_empty_asr_pass_is_not_cached_as_a_valid_transcript(self):
        result,files=AutoHinglish().transcribe([], 'en', 'en', duration=1.0)
        self.assertEqual(result['words'],[])
        self.assertEqual(files,[])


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
        self.assertIn('clip-0.00-2.00-auto-test-model-v5.words.json', [p.name for p in data])
        self.assertEqual(
            [(w['start'], w['end']) for w in result['words']],
            [(start, end) for _, start, end in raw],
        )
        self.assertEqual([w['text'] for w in result['words']], ['namaste', 'GTA,', 'khelega'])


if __name__ == '__main__':
    unittest.main()
