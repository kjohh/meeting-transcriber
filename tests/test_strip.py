"""Where the strip lands when it is let go. No window: only the arithmetic."""
import unittest

import _env  # noqa: F401
import strip


class Notch(unittest.TestCase):
    # A MacBook's display, 1512 × 982, with its notch.
    AT = {"w": 185, "h": 32, "middle": 756, "top": 982}

    def test_near_the_top_edge(self):
        for x, y, want in ((756, 981, True), (756, 982, True), (600, 930, True),
                           (756, 920, False), (400, 981, False)):
            self.assertIs(strip.near(self.AT, x, y), want, (x, y))

    def test_a_display_above_can_be_crossed(self):
        """Arranged over the MacBook, its lowest row is just above the notch."""
        for y in (983, 1000, 1400):
            self.assertFalse(strip.near(self.AT, 756, y), y)


if __name__ == "__main__":
    unittest.main()
