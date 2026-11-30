"""Contract checks for Strong Mode and Strong Moment defaults."""
from __future__ import annotations

import unittest
from pathlib import Path

import candidate_ranking
import curation
import learn

ROOT = Path(__file__).resolve().parents[1]


class StrongDefaults(unittest.TestCase):
    def test_strong_moment_is_registered_and_context_led(self):
        self.assertIn('strong_moment', curation.PROFILES)
        balanced = curation.profile_weights(learn.DEFAULT, 'balanced')
        strong = curation.profile_weights(learn.DEFAULT, 'strong_moment')
        self.assertGreater(strong['llm'], balanced['llm'])
        self.assertGreater(strong['words'], balanced['words'])
        self.assertEqual(curation.profile_weights(learn.DEFAULT, 'action'), learn.DEFAULT)

    def test_strong_moment_biases_stage_ranking_toward_evidence_and_context(self):
        config = curation.ranking_config('strong_moment')
        default = candidate_ranking.DEFAULT_WEIGHTS
        self.assertGreater(config['weights']['context_value'], default['context_value'])
        self.assertGreater(config['weights']['evidence_coverage'], default['evidence_coverage'])
        self.assertGreater(config['overlap_penalty'], candidate_ranking.RankingConfig.overlap_penalty)
        self.assertEqual(curation.ranking_config('balanced'), {})

    def test_strong_moment_penalizes_repetition_and_weak_evidence(self):
        strong = [
            {'start': 0, 'end': 30, 'rank': .90, 'kind': 'action', 'transcript': 'police chase car crash', 'features': {'llm': .8}},
            {'start': 5, 'end': 35, 'rank': .89, 'kind': 'action', 'transcript': 'police chase car crash', 'features': {'llm': .8}},
            {'start': 80, 'end': 110, 'rank': .85, 'kind': 'humour', 'transcript': 'funny keys', 'features': {'llm': .4, 'words': .3, 'motion': .2, 'loud': .2}},
        ]
        chosen = curation.select(strong, 2, 'strong_moment')
        self.assertEqual(chosen[0]['start'], 80)
        self.assertEqual(len({c['start'] for c in chosen}), 2)
        self.assertNotIn(5, [c['start'] for c in chosen])

    def test_defaults_reach_direct_queue_and_analysis_jobs(self):
        app = (ROOT / 'app.py').read_text(encoding='utf-8')
        standalone = (ROOT / 'standalone.py').read_text(encoding='utf-8')
        index = (ROOT / 'index.html').read_text(encoding='utf-8')
        extras = (ROOT / 'extras.js').read_text(encoding='utf-8')
        app_js = (ROOT / 'app.js').read_text(encoding='utf-8')

        self.assertIn("ANALYSIS_MODES=('fast','deep','strong')", app)
        self.assertIn("mode=b.get('mode','strong')", app)
        self.assertIn("profile=b.get('moment_profile',curation.DEFAULT_PROFILE)", app)
        self.assertIn("mode in ('deep','strong')", app)

        self.assertIn("<option value=\"strong\" selected>", index)
        self.assertIn('<option value="best_viral_moments" selected>', extras)
        self.assertIn("moment_profile:$('moment-profile')?.value||'best_viral_moments'", extras)
        self.assertIn("moment_profile:$('moment-profile')?.value||'best_viral_moments'", app_js)
        self.assertIn("mode=body.get('mode','strong')", standalone)
        self.assertIn("profile=body.get('moment_profile',curation.DEFAULT_PROFILE)", standalone)
        self.assertIn("mode in ('deep','strong')", standalone)

    def test_strong_checkpoints_do_not_reuse_preserved_checkpoint_id(self):
        stage = (ROOT / 'stage_engine.py').read_text(encoding='utf-8')
        self.assertIn('str(profile) == "strong_moment"', stage)
        self.assertIn('sid = sid + "sm"', stage)
        self.assertIn('str(profile) == "best_viral_moments"', stage)
        self.assertIn('sid = sid + "bvm"', stage)

    def test_best_viral_moments_is_default_and_uses_existing_evidence(self):
        self.assertEqual(curation.DEFAULT_PROFILE, 'best_viral_moments')
        self.assertIn('best_viral_moments', curation.PROFILES)
        weights = curation.profile_weights(learn.DEFAULT)
        balanced = curation.profile_weights(learn.DEFAULT, 'balanced')
        self.assertEqual(weights, curation.profile_weights(learn.DEFAULT, 'best_viral_moments'))
        self.assertGreater(weights['llm'], balanced['llm'])
        self.assertGreater(weights['chat'], balanced['chat'])
        self.assertGreater(weights['words'], balanced['words'])
        self.assertEqual(curation.profile_weights(learn.DEFAULT, 'action'), learn.DEFAULT)

    def test_best_viral_moments_ranking_config_is_valid_and_evidence_led(self):
        config = curation.ranking_config()
        strong = curation.ranking_config('strong_moment')
        self.assertEqual(config, curation.ranking_config('best_viral_moments'))
        for key in ('activity_intensity', 'audio_activity', 'visual_change',
                    'contextual_continuity', 'signal_consistency', 'context_value'):
            self.assertGreater(config['weights'][key], strong['weights'][key])
        for key in ('overlap_penalty', 'shared_event_penalty', 'crowding_penalty'):
            self.assertGreater(config[key], strong[key])
        settings = candidate_ranking.RankingConfig.from_mapping(
            {'preferred_min_seconds': 5.0, 'preferred_max_seconds': 30.0, **config}
        )
        self.assertTrue(all(value >= 0 for value in settings.weights.values()))
        self.assertEqual(curation.ranking_config('balanced'), {})

    def test_best_viral_moments_final_selection_rejects_repeats(self):
        clips = [
            {'start': 0, 'end': 30, 'rank': .92, 'kind': 'action',
             'transcript': 'police chase car crash', 'features': {'llm': .8}},
            {'start': 5, 'end': 35, 'rank': .91, 'kind': 'action',
             'transcript': 'police chase car crash', 'features': {'llm': .8}},
            {'start': 80, 'end': 110, 'rank': .86, 'kind': 'humour',
             'transcript': 'funny keys',
             'features': {'llm': .4, 'words': .3, 'motion': .2, 'loud': .2, 'chat': .2}},
        ]
        chosen = curation.select(clips, 2)
        self.assertIn(0, [c['start'] for c in chosen])
        self.assertIn(80, [c['start'] for c in chosen])
        self.assertNotIn(5, [c['start'] for c in chosen])


if __name__ == '__main__':
    unittest.main()
