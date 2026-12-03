import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw

from autopcr.util.unit_recognizer import UnitRecognizer, imagemgr


class TeamRecognitionTest(unittest.IsolatedAsyncioTestCase):
    def test_adjacent_teams_outrank_a_strong_window_that_spans_both(self):
        boxes = tuple((64 * i, 20, 60, 60) for i in range(10))
        first, second = boxes[:5], boxes[5:]
        ranked = [(430, first), (415, second), (470, boxes[2:7])]
        self.assertEqual(UnitRecognizer._select_teams(ranked), [first, second])

    async def test_two_horizontal_teams_and_extra_boss_portrait(self):
        # Each synthetic portrait uses a solid color so the test exercises localization
        # and team selection without depending on the game's avatar CDN.
        img = Image.new('RGB', (880, 200), 'white')
        draw = ImageDraw.Draw(img)
        for first_x, first_id, count in ((10, 1, 6), (498, 7, 5)):
            for i in range(count):
                x = first_x + i * 70
                draw.rectangle((x, 30, x + 63, 93), fill=(40, first_id + i, 60))

        teams = await self.recognize(img)
        self.assertEqual(teams, [[5, 4, 3, 2, 1], [11, 10, 9, 8, 7]])

    async def test_vertical_teams_with_uneven_spacing_and_offsets(self):
        # Seven rows verify that vertical recognition has no three- or six-team limit.
        img = Image.new('RGB', (400, 800), 'white')
        draw = ImageDraw.Draw(img)
        for row, y in enumerate((10, 90, 215, 290, 385, 545, 678)):
            for col in range(5):
                x = 12 + 8 * row + 66 * col
                draw.rectangle((x, y, x + 60, y + 60), fill=(40, 10 + 5 * row + col, 60))

        teams = await self.recognize(img)
        self.assertEqual(teams, [list(range(14 + 5 * row, 9 + 5 * row, -1)) for row in range(7)])

    async def recognize(self, img):
        recognizer = UnitRecognizer()

        async def match(portrait):
            red, unit_id, blue = portrait.convert('RGB').getpixel((portrait.width // 2, portrait.height // 2))
            if (red, blue) != (40, 60):
                return 0, 0, 'Unknown', 0
            # The extra portrait on the first row is a weak false positive.
            return unit_id, 3, str(unit_id), 55 if unit_id == 6 else 90

        recognizer._recognize_team_portrait = match
        with patch.object(imagemgr, 'unit_icon', new_callable=AsyncMock, return_value=None):
            teams, preview = await recognizer.recognize_teams(img)
        self.assertTrue(preview)
        return teams
