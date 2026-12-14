"""Exercise portal and network transitions without using an account or network."""

from contextlib import ExitStack
import threading
import unittest
from unittest.mock import Mock, patch

import requests

import connectivity as net
from connectivity import NetworkStatus as Status
import net_monitor as cli
import net_monitor_gui as gui


ACTIVE = 'jQueryCallback({"error":"ok","user_name":"example"});'
SIGNED_OUT = 'jQueryCallback({"error":"not_online_error"});'
ROBOTS = "User-agent: *\nDisallow: /private/\n"
CONFIG = {"username": "example", "password": "test-only", "prevent_sleep_enabled": False,
          "check_interval": 600, "reconnect_retries": 1, "auto_login_enabled": True}


def response(body="", code=200, location=None):
    result = requests.Response()
    result.status_code = code
    if location:
        result.headers["Location"] = location
    result._content = body.encode()
    result._content_consumed = True
    return result


class ConnectivityTests(unittest.TestCase):
    def probe(self, *replies):
        with patch.object(net.requests, "Session") as session:
            self.session = session.return_value.__enter__.return_value
            self.session.get.side_effect = replies
            return net.probe_network()

    def test_signed_out_overrides_allowed_sites(self):
        for body in (SIGNED_OUT, '{"res":"not_online_error"}', 'not_online_error'):
            with self.subTest(body=body):
                self.assertIs(self.probe(response(body), response(ROBOTS)), Status.SIGN_IN_REQUIRED)
                self.assertEqual(self.session.get.call_count, 1)

    def test_portal_redirect_html_and_511(self):
        for reply in (response(code=302, location="https://net.szu.edu.cn/srun_portal_pc?ac_id=12"),
                      response("<script>location='/srun_portal_pc'</script>"), response(code=511)):
            with self.subTest(code=reply.status_code):
                self.assertIs(self.probe(response(ACTIVE), reply), Status.SIGN_IN_REQUIRED)

    def test_old_positive_signals_and_return_urls_cannot_establish_access(self):
        self.assertIs(self.probe(response(ACTIVE), response("Microsoft Connect Test"),
                                 response(code=204), response('<form action="/login?url=www.baidu.com">')),
                      Status.OFFLINE)

    def test_signed_in_without_internet_and_unplugged_network(self):
        for info in (response(ACTIVE), requests.ConnectionError()):
            self.assertIs(self.probe(info, requests.Timeout(), requests.exceptions.SSLError(),
                                     requests.ConnectionError()), Status.OFFLINE)

    def test_unknown_session_needs_two_distinct_successes(self):
        self.assertIs(self.probe(response("not JSON"), response(ROBOTS), response(code=500),
                                 response("<html>www.baidu.com</html>")), Status.OFFLINE)
        self.assertIs(self.probe(requests.Timeout(), response(ROBOTS), requests.Timeout(),
                                 response(ROBOTS)), Status.ONLINE)
        urls = [call.args[0] for call in self.session.get.call_args_list]
        self.assertEqual(len(set(urls)), 4)

    def test_protocol_upgrade_is_not_a_login_redirect(self):
        self.assertIs(self.probe(response(code=301, location=net.SRUN_STATUS_URL),
                                 response(ROBOTS), response(ROBOTS)), Status.ONLINE)

    def test_all_checks_are_direct_tls_without_credentials_or_redirects(self):
        self.assertIs(self.probe(response(ACTIVE), response(ROBOTS)), Status.ONLINE)
        self.assertFalse(self.session.trust_env)
        self.assertIn("no-cache", self.session.headers.update.call_args.args[0]["Cache-Control"])
        calls = self.session.get.call_args_list
        self.assertEqual(calls[0].args[0], "https://net.szu.edu.cn/cgi-bin/rad_user_info")
        for call in calls:
            self.assertTrue(call.args[0].startswith("https://"))
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertTrue(call.kwargs.get("verify", True))
            self.assertIn("_", call.kwargs["params"])
            self.assertLessEqual(set(call.kwargs["params"]), {"callback", "_"})

    def test_malformed_or_oversized_page_is_not_proof(self):
        self.assertIs(self.probe(response("[]"), response(ROBOTS + "x" * 17000),
                                 response(ROBOTS + "<form>login</form>")), Status.OFFLINE)


class ReconnectionTests(unittest.TestCase):
    def test_confirmation_delay_and_auto_login_switch(self):
        self.assertFalse(net.should_reconnect(Status.OFFLINE, 1, CONFIG))
        self.assertTrue(net.should_reconnect(Status.OFFLINE, 2, CONFIG))
        self.assertTrue(net.should_reconnect(Status.SIGN_IN_REQUIRED, 1, CONFIG))
        self.assertEqual(net.next_check_delay(600, Status.OFFLINE, 1, CONFIG), 3)
        self.assertEqual(net.next_check_delay(600, Status.OFFLINE, 2, CONFIG), 600)
        disabled = dict(CONFIG, auto_login_enabled=False)
        for status in Status:
            self.assertFalse(net.should_reconnect(status, 3, disabled))
            self.assertEqual(net.next_check_delay(600, status, 1, disabled), 600)

    def test_cli_reconnects_on_explicit_logout_only_when_configured(self):
        with patch.object(cli, "log"), patch.object(cli, "beep"), patch.object(cli, "SZUSrunClient") as client:
            client.return_value.do_login.return_value = {"success": False}
            for cfg in (dict(CONFIG, username=""), dict(CONFIG, auto_login_enabled=False)):
                cli.handle_disconnection(1, cfg, Status.SIGN_IN_REQUIRED)
            client.assert_not_called()
            cli.handle_disconnection(1, CONFIG, Status.SIGN_IN_REQUIRED)
            client.return_value.do_login.assert_called_once()

    def test_daemon_once_never_signs_in_but_monitor_does(self):
        with ExitStack() as stack:
            for name in ("_clear_daemon_stop_signal", "_write_daemon_pid", "_clear_daemon_pid",
                         "_daemon_stop_requested", "_is_daemon_process_running", "write_log",
                         "sleep_interruptible"):
                stack.enter_context(patch.object(gui, name, return_value=False))
            stack.enter_context(patch.object(gui, "load_config", return_value=CONFIG))
            stack.enter_context(patch.object(gui, "probe_network", return_value=Status.SIGN_IN_REQUIRED))
            reconnect = stack.enter_context(patch.object(gui, "_daemon_auto_reconnect"))
            self.assertEqual(gui.run_daemon_monitor(run_once=True), 2)
            reconnect.assert_not_called()
            gui.run_daemon_monitor()
            reconnect.assert_called_once()

    def test_check_now_wakes_one_worker_and_shows_verified_recovery(self):
        app = Mock(monitoring=True, cfg=CONFIG, total_checks=0, success_count=0,
                   consecutive_failures=0, check_now=threading.Event())
        stop = threading.Event()
        app.after.side_effect = lambda delay, fn, *args: fn(*args)
        app._show_network = gui.NetMonitorApp._show_network.__get__(app)
        app._handle_auto_reconnect = gui.NetMonitorApp._handle_auto_reconnect.__get__(app)

        def countdown(*args):
            if app.total_checks == 1:
                # Simulate repeated button presses during the ten-minute wait.
                gui.NetMonitorApp._manual_check(app)
                gui.NetMonitorApp._manual_check(app)
            else:
                stop.set()
                app.check_now.set()

        app._show_countdown.side_effect = countdown
        with patch.object(gui, "beep"), patch.object(gui, "SZUSrunClient") as client, \
             patch.object(stop, "wait", return_value=False), patch.object(gui.time, "sleep"), \
             patch.object(net.requests, "Session") as session:
            client.return_value.do_login.return_value = {"success": True}
            session.return_value.__enter__.return_value.get.side_effect = [
                response(ACTIVE), response(ROBOTS), response(SIGNED_OUT),
                response(ACTIVE), response(ROBOTS),
            ]
            gui.NetMonitorApp._monitor_loop(app, stop, app.check_now)
            client.return_value.do_login.assert_called_once()
        labels = [call.kwargs["text"] for call in app.net_status_label.config.call_args_list]
        self.assertEqual(labels, [gui.tr("✅ 在线"), gui.tr("❌ 断网"), gui.tr("✅ 在线")])
        self.assertEqual(app.consecutive_failures, 0)

    def test_manual_check_without_monitoring_is_read_only(self):
        app = Mock(monitoring=False, manual_check_pending=True)
        app.after.side_effect = lambda delay, fn: fn()
        with patch.object(gui, "beep"), patch.object(gui, "SZUSrunClient") as client, \
             patch.object(gui, "probe_network", return_value=Status.SIGN_IN_REQUIRED):
            gui.NetMonitorApp._do_single_check(app)
            app._show_network.assert_called_once_with(Status.SIGN_IN_REQUIRED, 0)
            client.assert_not_called()

    def test_auth_success_without_internet_does_not_restore_online_label(self):
        app = Mock(cfg=CONFIG, consecutive_failures=2)
        stop = Mock()
        stop.is_set.return_value = stop.wait.return_value = False
        with patch.object(gui, "SZUSrunClient") as client, patch.object(gui, "check_network", return_value=False):
            client.return_value.do_login.return_value = {"success": True}
            gui.NetMonitorApp._handle_auto_reconnect(app, "example", "test-only", stop)
            app.after.assert_not_called()
            self.assertEqual(app.consecutive_failures, 2)


if __name__ == "__main__":
    unittest.main()
