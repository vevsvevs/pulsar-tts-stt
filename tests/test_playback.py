"""Deterministic checks for bounded, byte-transparent Wyoming pre-roll."""
import unittest
from types import SimpleNamespace
from playback import History, PreRoll


def chunk(n, rate=48000):
    return SimpleNamespace(data=dict(rate=rate, width=2, channels=1),
                           payload=bytes([n]) * (rate // 5))


class PreRollTest(unittest.TestCase):
    def test_fast_voice_opens_immediately_after_probe(self):
        history = History()
        roll = PreRoll(history)
        parts = [chunk(i) for i in range(6)]
        self.assertFalse(roll.push(parts[0], 10.))
        self.assertEqual(roll.push(parts[1], 10.03), parts[:2])
        for i, part in enumerate(parts[2:], 2):
            self.assertEqual(roll.push(part,10.+.03*i),[part])
        roll.finish()
        self.assertEqual(history.requests, 1)
        self.assertEqual(PreRoll(history).push(parts[0], 2.), parts[:1])

    def test_two_frames_in_one_sdk_packet_do_not_predict_fast_cpu(self):
        roll = PreRoll(History())
        parts = [chunk(i) for i in range(3)]
        self.assertFalse(roll.push(parts[0],0.))
        self.assertFalse(roll.push(parts[1],.0001))
        self.assertFalse(roll.push(parts[2],.235))
        self.assertEqual(roll.deadline,roll.WAIT)
        self.assertEqual(roll.release(.24),parts)

    def test_short_and_stalled(self):
        roll = PreRoll(History())
        part = chunk(1)
        self.assertFalse(roll.push(part, 1.))
        self.assertLessEqual(roll.deadline,1.25)
        self.assertEqual(roll.release(roll.deadline),[part])
        self.assertIsNone(roll.deadline)
        self.assertFalse(roll.release(2.))
        self.assertEqual(roll.push(part,4.),[part])
        self.assertAlmostEqual(roll.deficit,2.9)
        roll.finish()
        self.assertEqual(roll.history.requests,0)

    def test_slow_stream_has_bounds_and_no_dropped_frames(self):
        history = History()
        roll = PreRoll(history)
        parts = [chunk(i,24000) for i in range(30)]
        out = []
        for i,p in enumerate(parts):
            out.extend(roll.push(p,i*.12))
            self.assertLessEqual(len(roll.buffer),18)
        out.extend(roll.release(4.))
        roll.finish()
        self.assertEqual(out,parts)
        self.assertTrue(.25 < roll.waited <= roll.WAIT+.12)
        self.assertGreater(history.deficit,.5)
        self.assertFalse(PreRoll(history).fast)

    def test_unknown_format_flushes_without_guessing(self):
        roll=PreRoll(History())
        a,b=chunk(1),chunk(2,16000)
        self.assertFalse(roll.push(a,0.))
        self.assertEqual(roll.push(b,.01),[a,b])
        self.assertTrue(roll.open)


if __name__ == '__main__':
    unittest.main()
