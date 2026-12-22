"""rehab_coach 电脑端离线测试（不连设备、不联网）。

用法: python -B rehab_coach/test_local.py -v
"""
import importlib.util
import json
import math
import os
import random
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_main():
    spec = importlib.util.spec_from_file_location('rehab_main', HERE / 'main.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load_main()


def blank():
    return [-1] * 34


def wide_ok(aux=None):
    return {'angle': None, 'side': None, 'aux': aux or {}}


def drive(engine, series, start=0):
    """series: [(angle, person_count[, aux])] 每步 50 ms。"""
    events = []
    t = start
    for item in series:
        ang, pc = item[0], item[1]
        aux = item[2] if len(item) > 2 else {'trunk_lean': 2.0, 'elbow': 175.0}
        events += engine.feed(t, {'angle': ang, 'side': 'left', 'aux': aux}, pc)
        t += 50
    return events, t


class AngleTests(unittest.TestCase):
    def test_angle_at(self):
        pts = blank()
        pts[22:24] = [100, 0]      # hip
        pts[26:28] = [0, 0]        # knee
        pts[30:32] = [0, 100]      # ankle => 90°
        self.assertAlmostEqual(m.angle_at(pts, 11, 13, 15), 90.0, places=1)
        pts[22:24] = [200, 0]      # hip-knee-ankle 共线 => 180°
        pts[26:28] = [100, 0]
        pts[30:32] = [0, 0]
        self.assertAlmostEqual(m.angle_at(pts, 11, 13, 15), 180.0, places=1)
        pts[30:32] = [-1, -1]
        self.assertIsNone(m.angle_at(pts, 11, 13, 15))
        pts[30:32] = [0, 100]
        pts[22:24] = [100, 0]
        self.assertIsNone(m.angle_at(pts, 11, 13, 15))  # 退化向量

    def test_trunk_lean(self):
        pts = blank()
        pts[10:12] = [200, 100]    # left shoulder
        pts[22:24] = [200, 300]    # left hip
        self.assertAlmostEqual(m.trunk_lean_deg(pts, 'left'), 0.0, places=1)
        pts[10:12] = [300, 100]
        self.assertAlmostEqual(m.trunk_lean_deg(pts, 'left'),
                               math.degrees(math.atan2(100, 200)), places=1)
        pts[10:12] = [100, 100]    # 前倾与后仰都取绝对值
        self.assertAlmostEqual(m.trunk_lean_deg(pts, 'left'),
                               math.degrees(math.atan2(100, 200)), places=1)

    def test_measure_knee_and_shoulder(self):
        pts = blank()
        # left knee 90°（hip 在上，ankle 在右）
        pts[10:12] = [200, 200]    # left shoulder
        pts[22:24] = [200, 300]
        pts[26:28] = [200, 400]
        pts[30:32] = [300, 400]
        res = m.measure(pts, m.movement_spec('sit_stand'))
        self.assertEqual(res['side'], 'left')
        self.assertAlmostEqual(res['angle'], 90.0, places=1)
        self.assertAlmostEqual(res['aux']['trunk_lean'], 0.0, places=1)
        # 肩前屈：躯干竖直、上臂水平向右 => 90°
        pts[14:16] = [300, 200]    # left elbow
        pts[18:20] = [400, 200]    # left wrist
        res = m.measure(pts, m.movement_spec('shoulder_flexion'))
        self.assertEqual(res['side'], 'left')
        self.assertAlmostEqual(res['angle'], 90.0, places=1)
        self.assertAlmostEqual(res['aux']['elbow'], 180.0, places=1)

    def test_measure_missing(self):
        res = m.measure(blank(), m.movement_spec('sit_stand'))
        self.assertIsNone(res['angle'])
        self.assertIsNone(res['side'])


class EngineTests(unittest.TestCase):
    def test_sit_stand_full_rep(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        series = [(90, 1)] * 20 + [(170, 1)] * 8 + [(90, 1)] * 10
        events, _ = drive(eng, series)
        reps = [p for k, p in events if k == 'rep']
        self.assertEqual(len(reps), 1)
        self.assertEqual(eng.count, 1)
        self.assertEqual(eng.total(), 1)
        self.assertAlmostEqual(reps[0]['peak'], 170.0, places=1)
        self.assertEqual(reps[0]['flags'], [])
        self.assertGreaterEqual(reps[0]['cycle_ms'], 1500)
        self.assertEqual(eng.state, 'start')  # 已回到起始相，可继续下一次

    def test_two_reps(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        one = [(90, 1)] * 20 + [(170, 1)] * 8 + [(90, 1)] * 10
        series = one + [(170, 1)] * 8 + [(90, 1)] * 10
        events, _ = drive(eng, series)
        self.assertEqual(eng.count, 2)
        self.assertEqual([p['index'] for k, p in events if k == 'rep'], [1, 2])

    def test_half_and_jitter_do_not_count(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        series = [(90, 1)] * 20 + [(140, 1)] * 10 + [(90, 1)] * 10
        drive(eng, series)
        self.assertEqual(eng.count, 0)
        eng2 = m.RepEngine(m.movement_spec('sit_stand'))
        series = [(90, 1)] * 20 + [(150, 1), (95, 1)] * 15 + [(90, 1)] * 10
        drive(eng2, series)
        self.assertEqual(eng2.count, 0)

    def test_hold_time_too_short(self):
        # 目标相只停 1 帧（< hold_ms=220）不应翻转状态
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        series = [(90, 1)] * 20 + [(170, 1)] * 3 + [(90, 1)] * 10
        drive(eng, series)
        self.assertEqual(eng.count, 0)

    def test_lost_disarms_and_requires_start(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        events, t = drive(eng, [(90, 1)] * 20)            # 站好起始相
        self.assertEqual(eng.state, 'start')
        events2, t = drive(eng, [(None, 0)] * 16, t)      # 丢人 800ms > loss_ms
        self.assertTrue(any(k == 'disarm' for k, _ in events2))
        self.assertEqual(eng.state, 'idle')
        # 回来直接进目标相：不计数，也不武装
        drive(eng, [(170, 1)] * 10, t)
        self.assertEqual(eng.state, 'idle')
        # 回起始相 → 再完整一次才算 1
        events3, t = drive(eng, [(90, 1)] * 10 + [(170, 1)] * 10 + [(90, 1)] * 10, t + 500)
        self.assertEqual([p for k, p in events3 if k == 'rep'].__len__(), 1)
        self.assertEqual(eng.count, 1)

    def test_multi_person_pauses_without_false_count(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        events, t = drive(eng, [(90, 1)] * 20 + [(170, 1)] * 10)
        self.assertEqual(eng.state, 'target')
        events2, t = drive(eng, [(170, 2)] * 16 + [(170, 1)] * 5 + [(90, 1)] * 12, t)
        self.assertTrue(any(k == 'disarm' for k, _ in events2))
        self.assertEqual(eng.count, 0)
        self.assertEqual(eng.presence, 'ok')

    def test_manual_and_reject(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        drive(eng, [(90, 1)] * 20 + [(170, 1)] * 8 + [(90, 1)] * 10)
        self.assertEqual(eng.total(), 1)
        self.assertEqual(eng.manual(1), 2)
        self.assertEqual(eng.manual(-1), 1)
        self.assertTrue(eng.reject_last())
        self.assertEqual(eng.count, 0)
        self.assertEqual(len(eng.reps), 0)
        self.assertFalse(eng.reject_last())
        self.assertEqual(eng.corrections[0]['kind'], 'manual')
        self.assertEqual(eng.corrections[-1]['kind'], 'reject_last')
        self.assertGreaterEqual(eng.total(), 0)

    def test_pause_blocks_feed(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        drive(eng, [(90, 1)] * 20)
        eng.set_paused('手动暂停')
        events, _ = drive(eng, [(170, 1)] * 10 + [(90, 1)] * 10)
        self.assertEqual(events, [])
        self.assertEqual(eng.count, 0)
        self.assertEqual(eng.state, 'idle')
        eng.resume()
        drive(eng, [(90, 1)] * 10 + [(170, 1)] * 10 + [(90, 1)] * 10)
        self.assertEqual(eng.count, 1)

    def test_shoulder_flags_bent_elbow_and_lean(self):
        spec = m.movement_spec('shoulder_flexion')
        eng = m.RepEngine(spec)
        bad = {'trunk_lean': 30.0, 'elbow': 120.0}
        ok = {'trunk_lean': 3.0, 'elbow': 175.0}
        series = [(10, 1, ok)] * 20 + [(150, 1, bad)] * 20 + [(10, 1, ok)] * 10
        events, _ = drive(eng, series)
        reps = [p for k, p in events if k == 'rep']
        self.assertEqual(len(reps), 1)
        self.assertIn('elbow_bent', reps[0]['flags'])
        self.assertIn('lean', reps[0]['flags'])
        self.assertNotIn('too_fast', reps[0]['flags'])

    def test_knee_ext_hold_short(self):
        spec = m.movement_spec('seated_knee_ext')
        eng = m.RepEngine(spec)
        series = [(90, 1)] * 30 + [(165, 1)] * 10 + [(90, 1)] * 12
        events, _ = drive(eng, series)
        reps = [p for k, p in events if k == 'rep']
        self.assertEqual(len(reps), 1)
        self.assertEqual(reps[0]['flags'], ['hold_short'])

    def test_shoulder_start_max_prevents_early_count(self):
        eng = m.RepEngine(m.movement_spec('shoulder_flexion'))
        series = [(10, 1)] * 20 + [(100, 1)] * 10 + [(10, 1)] * 10
        drive(eng, series)
        self.assertEqual(eng.count, 0)

    def test_synthetic_random_sequences_zero_error(self):
        """验收口径的合成回放：32 组随机序列（含 0–4 次、过渡帧、单帧抖动）计数误差为 0。"""
        rng = random.Random(20261222)
        total_reps = 0
        for case in range(32):
            n_reps = case % 5
            eng = m.RepEngine(m.movement_spec('sit_stand'))
            series = [(rng.uniform(85, 110), 1)] * rng.randint(12, 24)
            for _ in range(n_reps):
                series += [(rng.uniform(120, 155), 1)] * rng.randint(1, 3)
                series += [(rng.uniform(162, 178), 1)] * rng.randint(8, 18)
                if rng.random() < 0.4:                      # 目标相内单帧抖动（< hold_ms 不应翻转）
                    series += [(rng.uniform(120, 150), 1)]
                    series += [(rng.uniform(162, 178), 1)] * rng.randint(2, 4)
                series += [(rng.uniform(120, 155), 1)] * rng.randint(1, 3)
                series += [(rng.uniform(85, 110), 1)] * rng.randint(10, 18)
            drive(eng, series)
            self.assertEqual(eng.count, n_reps, 'case %d' % case)
            self.assertEqual(eng.total(), n_reps, 'case %d' % case)
            total_reps += n_reps
        self.assertGreater(total_reps, 60)


class SessionTests(unittest.TestCase):
    def make_engine(self):
        eng = m.RepEngine(m.movement_spec('sit_stand'))
        drive(eng, [(90, 1)] * 20 + [(170, 1)] * 8 + [(90, 1)] * 10)
        return eng

    def test_build_and_local_summary(self):
        eng = self.make_engine()
        session = m.build_session('20261222_100000_1', 'sit_stand', m.movement_spec('sit_stand'),
                                  10, eng, 42, 'normal', created='2026-12-22 10:00:00')
        self.assertEqual(session['total_reps'], 1)
        self.assertEqual(session['stop_reason_text'], '正常结束')
        text = '\n'.join(m.local_summary(session))
        self.assertIn('完成 1 次', text)
        self.assertIn('不构成医疗诊断', text)
        stats = m.cloud_stats(session)
        self.assertNotIn('reps', stats)
        self.assertEqual(stats['rep_peaks'], [170.0])
        self.assertEqual(stats['target_reps'], 10)

    def test_save_load_sessions(self):
        eng = self.make_engine()
        with tempfile.TemporaryDirectory() as tmp:
            s1 = m.build_session('20261222_100000_1', 'sit_stand', m.movement_spec('sit_stand'),
                                 10, eng, 42, 'normal')
            s2 = m.build_session('20261222_110000_1', 'sit_stand', m.movement_spec('sit_stand'),
                                 10, eng, 50, 'pain')
            s2['cloud_summary'] = '云端示例'
            p = m.save_session(s1, tmp)
            m.save_session(s2, tmp)
            self.assertTrue(Path(p).is_file())
            loaded = m.load_sessions(tmp, 10)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0]['id'], '20261222_110000_1')
            self.assertEqual(loaded[0]['cloud_summary'], '云端示例')
            self.assertEqual(m.session_path({'id': '../evil id'}, tmp).name, 'evilid.json')

    def test_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'prescription.json'
            path.write_text(json.dumps({
                'sit_stand': {'target_reps': 15, 'target_min': 165, 'bad_key': 1},
                'unknown': {'target_reps': 3},
            }), encoding='utf-8')
            over = m.load_overrides(path)
            self.assertEqual(over, {'sit_stand': {'target_reps': 15, 'target_min': 165}})
            spec = m.movement_spec('sit_stand', over)
            self.assertEqual(spec['target_reps'], 15)
            self.assertEqual(spec['target_min'], 165)
            self.assertEqual(m.movement_spec('sit_stand')['target_min'], 160.0)
        self.assertEqual(m.load_overrides(Path('/nonexistent/x.json')), {})

    def test_cloud_text_clean_and_wrap(self):
        self.assertEqual(m.clean_cloud_text('  a\r\n\n b  '), 'a\nb')
        lines = m.wrap_cn('动作：测试测试测试测试；完成 10 次（目标 10 次）', 12)
        self.assertTrue(all(sum(0.55 if ord(ch) < 128 else 1 for ch in line) <= 13.01 for line in lines))
        self.assertTrue(all(line[0] not in m.NO_LINE_START for line in lines if line))
        self.assertEqual(''.join(lines), '动作：测试测试测试测试；完成 10 次（目标 10 次）')

    def test_pcm_tone(self):
        b = m.pcm_tone('count')
        self.assertEqual(len(b), int(16000 * 0.06) * 2)
        self.assertGreater(len(m.pcm_tone('go')), 0)
        self.assertGreater(len(m.pcm_tone('stop')), 0)
        self.assertEqual(len(b) % 2, 0)

    def test_hit(self):
        self.assertTrue(m.hit(10, 10, (0, 0, 20, 20)))
        self.assertFalse(m.hit(20, 10, (0, 0, 20, 20)))

    @unittest.skipIf(os.name == 'nt', 'POSIX 权限位语义在 Windows 不可用')
    def test_read_key_posix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'key'
            path.write_text('sk-test-123456', encoding='utf-8')
            os.chmod(path, 0o600)
            self.assertEqual(m.read_key([path]), 'sk-test-123456')
            os.chmod(path, 0o644)
            with self.assertRaises(m.Notice):
                m.read_key([path])
            with self.assertRaises(m.Notice):
                m.read_key([Path(tmp) / 'missing'])


if __name__ == '__main__':
    unittest.main(verbosity=2)