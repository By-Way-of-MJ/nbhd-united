"""Walk cards reach Telegram and LINE as map links, never as raw JSON."""

import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from apps.router.guide_card import guide_cards_to_links
from apps.tenants.services import create_tenant

WALK = {
    "v": 1,
    "title": "Nakano, one hour",
    "stops": [
        {"name": "Nakano Broadway", "note": "Vintage toys", "lat": 35.7089, "lon": 139.6656},
        {"name": "Kissa & Co"},
    ],
}


def _card(payload) -> str:
    return "```nbhd-guide\n" + json.dumps(payload, ensure_ascii=False) + "\n```"


class GuideCardsToLinksTest(SimpleTestCase):
    def test_stops_become_numbered_map_links_between_the_prose(self):
        text = guide_cards_to_links(f"Here you go.\n\n{_card(WALK)}\n\nEnjoy!")
        self.assertEqual(
            text,
            "Here you go.\n\n"
            "**Nakano, one hour**\n"
            "1. [Nakano Broadway](https://maps.apple.com/?q=Nakano+Broadway&ll=35.7089%2C139.6656): Vintage toys\n"
            "2. [Kissa & Co](https://maps.apple.com/?q=Kissa+%26+Co)\n\n"
            "Enjoy!",
        )

    def test_unreadable_or_empty_cards_disappear_without_json(self):
        for card in ("```nbhd-guide\n{broken\n```", '```nbhd-guide\n{"v": 1', _card({"stops": []}), _card([1])):
            with self.subTest(card=card):
                self.assertEqual(guide_cards_to_links(f"Try the park.\n\n{card}"), "Try the park.")

    def test_masked_names_stay_out_of_the_address(self):
        """The real name is put back later, and would break a link it sits in."""
        text = guide_cards_to_links(
            _card({"stops": [{"name": "[PLACE_1]", "lat": 1.5, "lon": 2}, {"name": "[ORG_2]"}]})
        )
        self.assertEqual(text, "1. [PLACE_1] ([map](https://maps.apple.com/?ll=1.5%2C2))\n2. [ORG_2]")
        bare = guide_cards_to_links(_card({"stops": [{"name": "PLACE_1", "lat": 1.5, "lon": 2}]}))
        self.assertEqual(bare, "1. PLACE_1 ([map](https://maps.apple.com/?ll=1.5%2C2))")

    def test_other_text_and_code_blocks_are_untouched(self):
        for text in ("", "Hello\n\n\n\nthere", "```python\nprint(1)\n```"):
            self.assertEqual(guide_cards_to_links(text), text)


class GuideCardChannelTest(TestCase):
    """Each path that sends to Telegram or LINE."""

    def _assert_links_only(self, sent: str):
        self.assertIn("maps.apple.com", sent)
        self.assertIn("Nakano Broadway", sent)
        self.assertNotIn("nbhd-guide", sent)
        self.assertNotIn('"stops"', sent)

    def setUp(self):
        self.tenant = create_tenant(display_name="Walks", telegram_chat_id=970001)

    @override_settings(TELEGRAM_BOT_TOKEN="t", LINE_CHANNEL_ACCESS_TOKEN="l")
    def test_scheduled_messages(self):
        from apps.router.cron_delivery import CronDeliveryView

        view = CronDeliveryView()
        tid = str(self.tenant.id)
        response = MagicMock(status_code=200, is_success=True)
        response.json.return_value = {"ok": True, "result": {"message_id": 1}, "sentMessages": []}
        for send in (
            lambda: view._send_via_telegram(tenant_id=tid, chat_id=1, message_text=_card(WALK), parse_mode=""),
            lambda: view._send_via_line(tenant_id=tid, line_user_id="U1", message_text=_card(WALK)),
        ):
            with patch("apps.router.cron_delivery.httpx.Client") as client:
                post = client.return_value.__enter__.return_value.post
                post.return_value = response
                send()
            self._assert_links_only(json.dumps(post.call_args.kwargs["json"], ensure_ascii=False))

    def test_line_reply(self):
        from apps.router.line_webhook import relay_ai_response_to_line

        with patch("apps.router.line_webhook._send_line_messages", return_value=True) as send:
            relay_ai_response_to_line(self.tenant, "U1", _card(WALK))
        self._assert_links_only(json.dumps(send.call_args.args[1], ensure_ascii=False))

    def test_telegram_replies(self):
        from apps.router.pending_queue import relay_ai_response_to_telegram
        from apps.router.poller import TelegramPoller

        with (
            patch("apps.router.pending_queue.telegram_inbound_enabled", return_value=True),
            patch("apps.router.pending_queue._send_telegram_html_chunks") as send,
        ):
            relay_ai_response_to_telegram(self.tenant, 1, _card(WALK))
        self._assert_links_only(send.call_args.args[1])

        poller = TelegramPoller.__new__(TelegramPoller)
        with patch.object(TelegramPoller, "_send_markdown") as send:
            poller._send_rich_response(1, self.tenant, _card(WALK))
        self._assert_links_only(send.call_args.args[1])
