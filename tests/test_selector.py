import random
import unittest

from photoframe.selector import RANDOM, SHUFFLE, clean_bag, insert_into_bag, pick_next


class SelectorTest(unittest.TestCase):
    def test_round_contains_all_enabled_once(self):
        ids = [1, 2, 3, 4, 5]
        rng = random.Random(42)
        bag: list[int] = []
        last = None
        seen = []
        for _ in range(5):
            res = pick_next(ids, bag, last, rng=rng)
            seen.append(res.photo_id)
            bag, last = res.bag, res.last_shown_id
        self.assertEqual(sorted(seen), ids)
        self.assertEqual(bag, [])

    def test_new_round_first_differs_from_last_shown(self):
        for seed in range(30):
            rng = random.Random(seed)
            res = pick_next([1, 2, 3], [], last_shown_id=1, rng=rng)
            self.assertNotEqual(res.photo_id, 1)

    def test_single_enabled_photo_can_repeat(self):
        res = pick_next([7], [], last_shown_id=7)
        self.assertEqual(res.photo_id, 7)
        self.assertEqual(res.bag, [])

    def test_disabled_photo_removed_from_bag(self):
        res = pick_next([1, 3, 4], [1, 2, 3, 4], last_shown_id=None, rng=random.Random(1))
        self.assertNotIn(2, res.bag)
        self.assertIn(res.photo_id, [1, 3, 4])
        self.assertEqual(res.bag, [3, 4])

    def test_empty_library_returns_none(self):
        res = pick_next([], [1, 2], last_shown_id=1)
        self.assertIsNone(res.photo_id)
        self.assertEqual(res.bag, [])
        self.assertEqual(res.last_shown_id, 1)

    def test_insert_new_photos_into_bag(self):
        rng = random.Random(3)
        bag = insert_into_bag([1, 2], [2, 3, 4], rng=rng)
        self.assertEqual(sorted(bag), [1, 2, 3, 4])
        self.assertEqual(len(bag), 4)
        self.assertEqual(bag.count(2), 1)

    def test_clean_bag_filters_and_dedups(self):
        self.assertEqual(clean_bag([1, 2, 2, 3, 5], [1, 3, 5]), [1, 3, 5])

    def test_random_mode_avoids_consecutive_repeat(self):
        rng = random.Random(9)
        last = None
        for _ in range(50):
            res = pick_next([1, 2], [], last, mode=RANDOM, rng=rng)
            self.assertIn(res.photo_id, (1, 2))
            if last is not None:
                self.assertNotEqual(res.photo_id, last)
            last = res.last_shown_id

    def test_unknown_mode_raises(self):
        with self.assertRaises(ValueError):
            pick_next([1], [], None, mode="unknown")


if __name__ == "__main__":
    unittest.main()
