import unittest

try:
    from federal_filter import clean_post as clean
except ModuleNotFoundError as e:
    if e.name != "federal_filter":
        raise
    from test_radar_routing import load_post_processor
    clean, _ = load_post_processor()


class PromoTests(unittest.TestCase):
    def test_promo(self):
        news = "В городе объявлено предупреждение."
        for promo in (
            "⚪ Список отдельных каналов оповещений по городам, существует риск блокировки основного канала, советуем подписаться на свой город:",
            "📌 Спи\u200bсок каналов по регионам:\nМосква — https://t.me/example",
            "Подпишитесь на наш резервный канал",
            "Советуем подписаться на свой город:\n@somechannel",
            "Есть риск блокировки нашего основного канала. Выберите свой город ниже",
        ):
            with self.subTest(promo=promo):
                self.assertEqual(clean(promo), "")
                self.assertEqual(clean(news + "\n\n" + promo), news)
                self.assertEqual(clean(news + " " + promo), news)

    def test_keep_public_information(self):
        for text in ("Список пунктов временного размещения по городам.", "Существует риск блокировки дорог."):
            self.assertEqual(clean(text), text)
        self.assertIn("Отбой", clean("Список каналов по регионам:\n🟢 Отбой опасности."))
