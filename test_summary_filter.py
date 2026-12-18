import unittest

from test_radar_routing import load_post_processor
clean, _ = load_post_processor()

SCREEN = "В течение дня в период с 8.00 мск до 20.00 мск дежурными силами ПВО уничтожены 20 украинских беспилотных летательных аппаратов самолетного типа над территориями Белгородской, Брянской, Курской и Липецкой областей."


class SummaryFilterTests(unittest.TestCase):
    def test_exact_post_with_different_markers(self):
        for prefix in ("", "🔴 ", "🟡 ", "⚪️ ", "❗️ "):
            self.assertEqual(clean(prefix + SCREEN), "")

    def test_variants(self):
        for text in (
            SCREEN.replace("дня", "прошедшей ночи").replace(" ", "\n"),
            "С 08:00 до 20:00 МСК уничтожено 20 БПЛА.",
            "За минувшие сутки сбили 15 дронов.",
            "За ночь над Ленинградской областью перехвачены БПЛА.",
            "За день сбито 12 БП\u200bЛА.\n@vrv_radar",
            "Над Белгородской и Курской областями уничтожены 20 БПЛА.",
            "Перехвачено 10 БПЛА над территориями ... Ленинградской",
        ):
            with self.subTest(text=text):
                self.assertEqual(clean(text), "")

    def test_unrelated_notices(self):
        for text in ("В течение дня возможен сильный ветер.", "Отбой опасности на всех ранее объявленных территориях.",
                     "Курская и Белгородская области. Отбой опасности по БПЛА.",
                     "С 08:00 до 20:00 изменён график транспорта."):
            self.assertTrue(clean(text))
