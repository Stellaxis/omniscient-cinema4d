"""Check that phone frame-rate assertions use their own report clock."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/performance'))
from run_phone_performance import assess_pacing, image_change_rates, movement_freshness, phase_presentation_gaps, presentation_rates


class PhonePerformanceMetricsTests(unittest.TestCase):
    @staticmethod
    def pacing():
        return {'elapsed_s':600, 'average_fps':{'capture':30, 'presented':30},
                'minimum_5s_fps':{'capture':29, 'presented':29},
                'presentation_freezes':1, 'decoder_freezes':1,
                'sender_worst_window_p95_ms':50.1, 'sender_max_gap_ms':150,
                'connection_longest_presentation_gap_ms':150,
                'phase_presentation_gaps':{'known_phase_gap_ms':150, 'freeze_duration_ms':150,
                                            'unresolved_multi_freeze_reports':0}}

    def test_minor_jitter_warns_but_visible_pause_fails(self):
        metrics = self.pacing()
        failed, warnings = assess_pacing(metrics, 30, 'practical')
        self.assertEqual(failed, [])
        self.assertIn('sender_jitter', warnings)
        self.assertIn('freeze', assess_pacing(metrics, 30, 'strict')[0])
        metrics['phase_presentation_gaps']['known_phase_gap_ms'] = 1000
        self.assertIn('visible_presentation_pause', assess_pacing(metrics, 30, 'practical')[0])
        metrics['phase_presentation_gaps']['known_phase_gap_ms'] = 150
        metrics['phase_presentation_gaps']['freeze_duration_ms'] = 4000
        self.assertIn('repeated_presentation_hitches', assess_pacing(metrics, 30, 'practical')[0])

    def test_startup_peak_does_not_poison_later_phase_gap_measurements(self):
        previous = {'report_sequence':1, 'longest_presentation_gap_ms':1000,
                    'freeze_count_total':1, 'total_freeze_duration_ms':1000}
        current = {**previous, 'report_sequence':2, 'freeze_count_total':2,
                   'total_freeze_duration_ms':1150, 'ongoing_presentation_gap_ms':30}
        gaps = phase_presentation_gaps([{'presentation':previous}, {'presentation':current}])
        self.assertEqual(gaps['known_phase_gap_ms'], 150)
        self.assertEqual(gaps['freeze_duration_ms'], 150)
        current['total_freeze_duration_ms'] = 2000
        self.assertEqual(phase_presentation_gaps([{'presentation':previous}, {'presentation':current}])['known_phase_gap_ms'],1000)

    @staticmethod
    def rows():
        # Delayed host delivery and repeated polls must not change a 30 fps rate.
        rows = []
        for seq, received in enumerate((10.1, 12.8, 14.1, 17.0, 18.1, 21.0), 1):
            report = {'report_sequence':seq, 'observed_at_unix':seq * 2,
                      'received_at_host':received, 'frames_presented_total':seq * 60}
            rows.extend([{'observed_at_host':10.0, 'presentation':report}] * 3)
        return rows

    def test_network_polling_delay_does_not_create_false_frame_rate_dip(self):
        average, minimum, elapsed, span = presentation_rates(self.rows())
        self.assertEqual((average, minimum, elapsed, span), (30, 30, 10, 6))

    def test_real_rendered_frame_loss_is_measured(self):
        rows = self.rows()
        for row in rows:
            row['presentation']['frames_presented_total'] = row['presentation']['report_sequence'] * 50
        average, minimum, _, _ = presentation_rates(rows)
        self.assertEqual(average, 25)
        self.assertEqual(minimum, 25)

    def test_presentation_counter_reset_invalidates_measurement(self):
        rows = self.rows()
        rows[-1]['presentation']['frames_presented_total'] = 0
        with self.assertRaisesRegex(RuntimeError, 'reset'):
            presentation_rates(rows)

    def test_new_frame_counters_cannot_hide_a_stale_camera_image(self):
        rows = [{'t': index / 4, 'frame_crc32':123, 'camera_position':[index,0,0]}
                for index in range(13)]
        freshness = movement_freshness(rows)
        self.assertEqual(freshness['sampled_image_changes'], 0)
        self.assertEqual(freshness['sampled_camera_positions'], 13)
        self.assertEqual(freshness['longest_unchanged_image_s'], 3)

    def test_periodic_movement_changes_the_native_image(self):
        rows = [{'t': index / 4, 'frame_crc32':index // 2, 'camera_position':[index//2,0,0]}
                for index in range(13)]
        freshness = movement_freshness(rows)
        self.assertEqual(freshness['sampled_image_changes'], 6)
        self.assertEqual(freshness['longest_unchanged_image_s'], .5)

    def test_changing_images_cannot_hide_a_lower_viewport_refresh_rate(self):
        rows = [{'t':index/4,'frame_uniqueness':{'frames':index*30//4,'image_changes':index*24//4}}
                for index in range(41)]
        rates = image_change_rates(rows)
        self.assertEqual(rates['average_image_change_fps'],24)
        self.assertEqual(rates['minimum_5s_image_change_fps'],24)
        rows[-1]['frame_uniqueness']['image_changes'] = 0
        with self.assertRaisesRegex(RuntimeError,'reset'):
            image_change_rates(rows)


if __name__ == '__main__':
    unittest.main()
