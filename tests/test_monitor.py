"""Unit tests for Star Cineplex ticket availability and alert deduplication."""

from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from starcineplex_alert.client import (
    AvailabilityResult,
    ShowInfo,
    check_ticket_availability,
    is_show_sellable,
)
from starcineplex_alert.monitor import (
    AlertState,
    _merge_config,
    _resolve_date_filters,
    build_arg_parser,
    determine_new_alerts,
    mark_alerted,
)
from starcineplex_alert.notifier import (
    AlertConfig,
    format_alert_message,
    format_sms_message,
    notify_all,
    resolve_sms_provider,
    resolve_smtp_host,
    send_email,
    send_sms,
)


class ShowSellabilityTests(unittest.TestCase):
    def test_ignores_cancelled_and_past_shows(self) -> None:
        today = date(2026, 12, 7)
        cancelled_show = {
            "id": "show-1",
            "date": "2026-12-18",
            "status": "Cancelled",
            "availableSeats": 240,
            "onlineSeats": 240,
            "effectiveSalesChannel": "Both",
        }
        past_show = {
            "id": "show-2",
            "date": "2026-10-16",
            "status": "Selling",
            "availableSeats": 240,
            "onlineSeats": 240,
            "effectiveSalesChannel": "Both",
        }
        sold_out_show = {
            "id": "show-3",
            "date": "2026-12-18",
            "status": "Selling",
            "availableSeats": 0,
            "onlineSeats": 240,
            "effectiveSalesChannel": "Both",
        }
        counter_only_show = {
            "id": "show-4",
            "date": "2026-12-18",
            "status": "Selling",
            "availableSeats": 50,
            "onlineSeats": 0,
            "effectiveSalesChannel": "CounterOnly",
        }

        self.assertFalse(is_show_sellable(cancelled_show, today=today))
        self.assertFalse(is_show_sellable(past_show, today=today))
        self.assertFalse(is_show_sellable(sold_out_show, today=today))
        self.assertFalse(is_show_sellable(counter_only_show, today=today))

    def test_accepts_active_selling_show_and_branch_filter(self) -> None:
        today = date(2026, 12, 7)
        active_show = {
            "id": "show-live",
            "venueId": "v1",
            "date": "2026-12-18",
            "status": "Selling",
            "availableSeats": 120,
            "onlineSeats": 200,
            "effectiveSalesChannel": "Both",
        }
        venue = {"name": "Bashundhara City Shopping Mall, Panthapath", "slug": "bashundhara-city"}

        self.assertTrue(is_show_sellable(active_show, today=today))
        self.assertTrue(
            is_show_sellable(active_show, today=today, branch_filters=["bashundhara"], venue_info=venue)
        )
        self.assertFalse(
            is_show_sellable(active_show, today=today, branch_filters=["uttara"], venue_info=venue)
        )


class CheckAvailabilityTests(unittest.TestCase):
    def test_detects_coming_soon_with_only_cancelled_shows_as_not_selling(self) -> None:
        movie_payload = {
            "id": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
            "slug": "avengers-doomsday",
            "title": {"en": "Avengers: Doomsday"},
            "releaseDate": "2026-12-16",
            "localReleaseDate": "2026-12-18",
            "bdReleaseMode": "coming-soon",
            "releaseClassification": "ComingSoon",
            "isNowShowing": False,
        }
        shows_payload = [
            {
                "id": "old-cancelled",
                "movieId": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
                "venueId": "v1",
                "date": "2026-10-16",
                "time": "11:45",
                "format": "3D",
                "language": "en",
                "status": "Cancelled",
                "availableSeats": 243,
                "totalSeats": 248,
                "onlineSeats": 248,
                "effectiveSalesChannel": "Both",
                "priceRange": {"minPaisa": 55000, "maxPaisa": 65000},
            }
        ]

        def fake_fetch(url: str, timeout: int = 15):
            if "/catalog/api/movies/avengers-doomsday" in url:
                return movie_payload
            if "listing=on-sale" in url:
                return []
            if "/inventory/api/shows" in url:
                return shows_payload
            return []

        with patch("starcineplex_alert.client.fetch_json", side_effect=fake_fetch):
            result = check_ticket_availability(
                "avengers-doomsday",
                today=date(2026, 12, 7),
                venues_cache={"v1": {"name": "Bashundhara City", "slug": "bashundhara-city"}},
            )

        self.assertFalse(result.tickets_on_sale)
        self.assertEqual(result.active_shows, [])
        self.assertEqual(result.total_raw_shows, 1)

    def test_detects_live_selling_show(self) -> None:
        movie_payload = {
            "id": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
            "slug": "avengers-doomsday",
            "title": {"en": "Avengers: Doomsday"},
            "releaseDate": "2026-12-16",
            "localReleaseDate": "2026-12-18",
            "bdReleaseMode": "on-sale",
            "releaseClassification": "Released",
            "isNowShowing": True,
        }
        shows_payload = [
            {
                "id": "live-1",
                "movieId": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
                "venueId": "v1",
                "date": "2026-12-18",
                "time": "19:00",
                "format": "3D",
                "language": "en",
                "status": "Selling",
                "availableSeats": 200,
                "totalSeats": 248,
                "onlineSeats": 248,
                "effectiveSalesChannel": "Both",
                "priceRange": {"minPaisa": 55000, "maxPaisa": 65000},
            }
        ]

        def fake_fetch(url: str, timeout: int = 15):
            if "/catalog/api/movies/avengers-doomsday" in url:
                return movie_payload
            if "listing=on-sale" in url:
                return [movie_payload]
            if "/inventory/api/shows" in url:
                return shows_payload
            return []

        with patch("starcineplex_alert.client.fetch_json", side_effect=fake_fetch):
            result = check_ticket_availability(
                "avengers-doomsday",
                today=date(2026, 12, 7),
                venues_cache={"v1": {"name": "Bashundhara City", "slug": "bashundhara-city"}},
            )

        self.assertTrue(result.tickets_on_sale)
        self.assertEqual(len(result.active_shows), 1)
        show = result.active_shows[0]
        self.assertEqual(show.min_price_bdt, 550)
        self.assertEqual(show.max_price_bdt, 650)
        self.assertEqual(show.seat_url, "https://starcineplex.com/shows/live-1/seats")

    def test_date_filter_ignores_other_dates_even_when_movie_is_now_showing(self) -> None:
        movie_payload = {
            "id": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
            "slug": "avengers-doomsday",
            "title": {"en": "Avengers: Doomsday"},
            "releaseDate": "2026-12-16",
            "localReleaseDate": "2026-12-18",
            "bdReleaseMode": "on-sale",
            "releaseClassification": "Released",
            "isNowShowing": True,
        }
        shows_dec18_only = [
            {
                "id": "dec18-1",
                "movieId": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
                "venueId": "v1",
                "date": "2026-12-18",
                "time": "19:00",
                "format": "3D",
                "language": "en",
                "status": "Selling",
                "availableSeats": 200,
                "totalSeats": 248,
                "onlineSeats": 248,
                "effectiveSalesChannel": "Both",
                "priceRange": {"minPaisa": 55000, "maxPaisa": 65000},
            }
        ]
        shows_with_dec19 = shows_dec18_only + [
            {
                "id": "dec19-1",
                "movieId": "644a3bb9-0dca-4b45-87b4-f86c90936dc5",
                "venueId": "v1",
                "date": "2026-12-19",
                "time": "19:00",
                "format": "3D",
                "language": "en",
                "status": "Selling",
                "availableSeats": 240,
                "totalSeats": 248,
                "onlineSeats": 248,
                "effectiveSalesChannel": "Both",
                "priceRange": {"minPaisa": 55000, "maxPaisa": 65000},
            }
        ]

        def make_fake_fetch(shows):
            def fake_fetch(url: str, timeout: int = 15):
                if "/catalog/api/movies/avengers-doomsday" in url:
                    return movie_payload
                if "listing=on-sale" in url:
                    return [movie_payload]
                if "/inventory/api/shows" in url:
                    return shows
                return []
            return fake_fetch

        with patch("starcineplex_alert.client.fetch_json", side_effect=make_fake_fetch(shows_dec18_only)):
            res_before = check_ticket_availability(
                "avengers-doomsday",
                today=date(2026, 12, 17),
                venues_cache={"v1": {"name": "Bashundhara City", "slug": "bashundhara-city"}},
                date_filters=["2026-12-19"],
            )
        self.assertFalse(res_before.tickets_on_sale)
        self.assertEqual(res_before.active_shows, [])

        with patch("starcineplex_alert.client.fetch_json", side_effect=make_fake_fetch(shows_with_dec19)):
            res_after = check_ticket_availability(
                "avengers-doomsday",
                today=date(2026, 12, 17),
                venues_cache={"v1": {"name": "Bashundhara City", "slug": "bashundhara-city"}},
                date_filters=["2026-12-19"],
            )
        self.assertTrue(res_after.tickets_on_sale)
        self.assertEqual([s.show_id for s in res_after.active_shows], ["dec19-1"])


class DeduplicationTests(unittest.TestCase):
    def test_alerts_once_per_show_and_alerts_for_newly_added_shows(self) -> None:
        s1 = ShowInfo(
            show_id="s1",
            movie_id="m1",
            venue_id="v1",
            venue_name="SKS Tower",
            venue_slug="sks-tower",
            date="2026-12-18",
            time="16:00",
            format="3D",
            language="en",
            status="Selling",
            available_seats=100,
            total_seats=150,
            online_seats=150,
            sales_channel="Both",
            min_price_bdt=550,
            max_price_bdt=650,
            seat_url="https://starcineplex.com/shows/s1/seats",
        )
        s2 = ShowInfo(
            show_id="s2",
            movie_id="m1",
            venue_id="v1",
            venue_name="SKS Tower",
            venue_slug="sks-tower",
            date="2026-12-18",
            time="19:30",
            format="3D",
            language="en",
            status="Selling",
            available_seats=150,
            total_seats=150,
            online_seats=150,
            sales_channel="Both",
            min_price_bdt=550,
            max_price_bdt=650,
            seat_url="https://starcineplex.com/shows/s2/seats",
        )
        r1 = AvailabilityResult(
            movie_id="m1",
            slug="avengers-doomsday",
            title="Avengers: Doomsday",
            movie_url="https://starcineplex.com/movies/avengers-doomsday",
            release_date="2026-12-16",
            local_release_date="2026-12-18",
            bd_release_mode="on-sale",
            release_classification="Released",
            is_now_showing=True,
            is_listed_on_sale=True,
            active_shows=[s1],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            state = AlertState.load(state_path)

            should, new = determine_new_alerts(r1, state)
            self.assertTrue(should)
            self.assertEqual([s.show_id for s in new], ["s1"])

            mark_alerted(r1, new, state)
            state.save(state_path)

            reloaded = AlertState.load(state_path)
            should2, new2 = determine_new_alerts(r1, reloaded)
            self.assertFalse(should2)
            self.assertEqual(new2, [])

            r2 = AvailabilityResult(
                movie_id="m1",
                slug="avengers-doomsday",
                title="Avengers: Doomsday",
                movie_url="https://starcineplex.com/movies/avengers-doomsday",
                release_date="2026-12-16",
                local_release_date="2026-12-18",
                bd_release_mode="on-sale",
                release_classification="Released",
                is_now_showing=True,
                is_listed_on_sale=True,
                active_shows=[s1, s2],
            )
            should3, new3 = determine_new_alerts(r2, reloaded)
            self.assertTrue(should3)
            self.assertEqual([s.show_id for s in new3], ["s2"])

            title, body = format_alert_message(r2, new3)
            self.assertIn("Avengers: Doomsday", title)
            self.assertIn("19:30", body)
            self.assertIn("550-650 BDT", body)


class EmailAndSmsTests(unittest.TestCase):
    def _sample_show(self) -> ShowInfo:
        return ShowInfo(
            show_id="s1",
            movie_id="m1",
            venue_id="v1",
            venue_name="Bashundhara City",
            venue_slug="bashundhara-city",
            date="2026-12-18",
            time="19:00",
            format="3D",
            language="en",
            status="Selling",
            available_seats=180,
            total_seats=248,
            online_seats=248,
            sales_channel="Both",
            min_price_bdt=550,
            max_price_bdt=650,
            seat_url="https://starcineplex.com/shows/s1/seats",
        )

    def _sample_result(self, show: ShowInfo) -> AvailabilityResult:
        return AvailabilityResult(
            movie_id="m1",
            slug="avengers-doomsday",
            title="Avengers: Doomsday",
            movie_url="https://starcineplex.com/movies/avengers-doomsday",
            release_date="2026-12-16",
            local_release_date="2026-12-18",
            bd_release_mode="on-sale",
            release_classification="Released",
            is_now_showing=True,
            is_listed_on_sale=True,
            active_shows=[show],
        )

    def test_gmail_host_auto_resolution_and_smtp_send(self) -> None:
        cfg = AlertConfig(
            toast=False,
            sound=False,
            smtp_user="alice@gmail.com",
            smtp_password="app-password",
            email_to="alice@gmail.com, bob@example.com",
        )
        self.assertEqual(resolve_smtp_host(cfg), "smtp.gmail.com")

        with patch("starcineplex_alert.notifier.smtplib.SMTP") as mock_smtp:
            server = mock_smtp.return_value.__enter__.return_value
            send_email(cfg, "Tickets LIVE", "Showtimes ready", html_body="<p>Showtimes ready</p>")
            mock_smtp.assert_called_once_with("smtp.gmail.com", 587, timeout=20)
            server.starttls.assert_called_once()
            server.login.assert_called_once_with("alice@gmail.com", "app-password")
            server.send_message.assert_called_once()
            sent_msg = server.send_message.call_args[0][0]
            self.assertEqual(sent_msg["To"], "alice@gmail.com, bob@example.com")

    def test_bulksmsbd_normalizes_bd_number_and_checks_response(self) -> None:
        cfg = AlertConfig(
            toast=False,
            sound=False,
            sms_provider="bulksmsbd",
            sms_to="01711223344",
            bulksmsbd_api_key="test-key",
            bulksmsbd_sender_id="8809617",
        )
        self.assertEqual(resolve_sms_provider(cfg), "bulksmsbd")

        class FakeResp:
            status = 200

            def read(self) -> bytes:
                return b'{"response_code": 202, "success_message": "SMS Submitted Successfully"}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("starcineplex_alert.notifier.urllib.request.urlopen", return_value=FakeResp()) as mock_open:
            send_sms(cfg, "Alert", "Doomsday tickets live!")
            req = mock_open.call_args[0][0]
            self.assertEqual(req.full_url, "https://bulksmsbd.net/api/smsapi")
            body_txt = req.data.decode("utf-8")
            self.assertIn("number=8801711223344", body_txt)
            self.assertIn("api_key=test-key", body_txt)

    def test_notify_all_dispatches_email_and_sms_together(self) -> None:
        show = self._sample_show()
        result = self._sample_result(show)
        sms_text = format_sms_message(result, [show])
        self.assertIn("Avengers: Doomsday", sms_text)
        self.assertIn("Bashundhara City", sms_text)

        cfg = AlertConfig(
            toast=False,
            sound=False,
            smtp_user="alice@gmail.com",
            smtp_password="pw",
            email_to="alice@gmail.com",
            sms_provider="twilio",
            sms_to="+8801711223344",
            twilio_account_sid="AC123",
            twilio_auth_token="tok",
            twilio_from="+15005550006",
        )
        with (
            patch("starcineplex_alert.notifier.send_email") as mock_email,
            patch("starcineplex_alert.notifier.send_sms") as mock_sms,
        ):
            statuses = notify_all(cfg, result, [show])

        mock_email.assert_called_once()
        mock_sms.assert_called_once()
        self.assertEqual(statuses["email"], "sent")
        self.assertEqual(statuses["sms"], "sent (twilio)")

    def test_env_var_config_handles_empty_port_and_branches(self) -> None:
        args = build_arg_parser().parse_args(["--config", "nonexistent-config.json"])
        env = {
            "MOVIE": "avengers-doomsday",
            "DATES": "2026-12-19",
            "BRANCHES": "bashundhara, sks",
            "SMTP_PORT": "",
            "SMTP_USER": "alice@gmail.com",
            "SMTP_PASSWORD": "pw",
            "EMAIL_TO": "alice@gmail.com",
        }
        with patch.dict("os.environ", env, clear=False):
            movie, branches, _, _, cfg = _merge_config(args)
            dates = _resolve_date_filters(args)

        self.assertEqual(movie, "avengers-doomsday")
        self.assertEqual(dates, ["2026-12-19"])
        self.assertEqual(branches, ["bashundhara", "sks"])
        self.assertEqual(cfg.smtp_port, 587)
        self.assertEqual(resolve_smtp_host(cfg), "smtp.gmail.com")


if __name__ == "__main__":
    unittest.main()
