import unittest
from pathlib import Path

from score_board.AutoScoreDetector import detect_result


class VsDetectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        detector_dir = Path(detect_result.__file__).parent
        cls.config = detect_result.load_config(detector_dir / "config.json")

    def test_full_detection_and_debug_render_accept_original_assets(self):
        image = self._glyph_image()
        result = detect_result.detect_winner_from_image(image, self.config)

        self.assertTrue(result.is_vs)
        self.assertIn("vs_strong", result.scene_metrics)
        self.assertEqual(detect_result.render_debug_image(image, result).shape, image.shape)

    def _glyph_image(self, mask=None, color=(255, 255, 255), origin=(44, 40)):
        if mask is None:
            mask = detect_result._VS_TEMPLATE
        patch = detect_result.np.zeros((180, 256, 3), dtype='uint8')
        x, y = origin
        h, w = mask.shape
        patch[y:y + h, x:x + w][mask > 0] = color
        image = detect_result.np.zeros((720, 1280, 3), dtype='uint8')
        image[259:475, 499:806] = detect_result.cv2.resize(patch, (307, 216))
        return image

    def test_vs_on_black_background_is_recognized(self):
        detected, metrics, _ = detect_result.analyze_vs_scene(self._glyph_image(), self.config)
        self.assertTrue(detected)
        self.assertTrue(metrics['vs_strong'])

    def test_gray_vs_is_recognized(self):
        detected, _, _ = detect_result.analyze_vs_scene(self._glyph_image(color=(200, 200, 200)), self.config)
        self.assertTrue(detected)

    def test_saturated_red_and_blue_glyphs_are_rejected(self):
        for color in [(0, 0, 255), (255, 0, 0)]:
            detected, _, _ = detect_result.analyze_vs_scene(self._glyph_image(color=color), self.config)
            self.assertFalse(detected)

    def test_white_rectangle_is_rejected(self):
        mask = detect_result.np.full((110, 160), 255, dtype='uint8')
        detected, _, _ = detect_result.analyze_vs_scene(self._glyph_image(mask), self.config)
        self.assertFalse(detected)

    def test_individual_v_and_s_are_rejected(self):
        for side in ['left', 'right']:
            mask = detect_result._VS_TEMPLATE.copy()
            if side == 'left':
                mask[:, 78:] = 0
            else:
                mask[:, :78] = 0
            self.assertFalse(detect_result.analyze_vs_scene(self._glyph_image(mask), self.config)[0])

    def test_repeated_and_reversed_letters_are_rejected(self):
        v, s = detect_result._VS_TEMPLATE[:, :78], detect_result._VS_TEMPLATE[:, 78:]
        for left, right in [(v, v), (s, s), (s, v)]:
            mask = detect_result.np.zeros((110, 160), dtype='uint8')
            mask[:, :78] = detect_result.cv2.resize(left, (78, 110))
            mask[:, 78:] = detect_result.cv2.resize(right, (82, 110))
            self.assertFalse(detect_result.analyze_vs_scene(self._glyph_image(mask), self.config)[0])

    def test_position_and_scale_variations_are_recognized(self):
        for scale, origin in [(0.8, (20, 25)), (1.2, (35, 30)), (1.0, (70, 60))]:
            mask = detect_result.cv2.resize(detect_result._VS_TEMPLATE, (round(160 * scale), round(110 * scale)), interpolation=detect_result.cv2.INTER_NEAREST)
            self.assertTrue(detect_result.analyze_vs_scene(self._glyph_image(mask, origin=origin), self.config)[0])


if __name__ == "__main__":
    unittest.main()
