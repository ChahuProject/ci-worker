"""Unit tests for dual-platform screen recording, Pillow collage/overlay, 16 MiB streaming download,
and on-demand Web VNC (noVNC + OTK->HttpOnly Cookie + RFC 6455 WS bridge + Watchdog/pool_release safety)."""
from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from PIL import Image, ImageDraw

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
WORKFLOWS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import live_desktop_bridge  # noqa: E402
import live_desktop_client  # noqa: E402
import live_desktop_media  # noqa: E402


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (160, 90), rect: tuple[int, int, int, int] | None = None) -> bytes:
    img = Image.new("RGB", size, color)
    if rect is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(rect, fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _encode_masked_client_frame(payload: bytes, opcode: int = 0x2) -> bytes:
    mask = b"\x12\x34\x56\x78"
    first = 0x80 | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", first, 0x80 | length)
    elif length < 65536:
        header = struct.pack("!BBH", first, 0x80 | 126, length)
    else:
        header = struct.pack("!BBQ", first, 0x80 | 127, length)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return header + mask + masked


class TestRecordingAndMediaHelpers(unittest.TestCase):
    def test_ffmpeg_record_cmd_linux_and_windows_vdd_display2_and_transcode(self) -> None:
        # Linux x11grab (:99)
        linux_region = live_desktop_media.resolve_capture_region(
            "desktop",
            os_mode="linux",
            screens=[{"device": ":99", "x": 0, "y": 0, "width": 1920, "height": 1080}],
            display=":99",
        )
        linux_cmd = live_desktop_media.build_ffmpeg_record_cmd(
            "/usr/bin/ffmpeg",
            "/tmp/out.mp4",
            os_mode="linux",
            region=linux_region,
            fps=99,        # clamped to 30
            max_sec=120,   # clamped to 30
            scale=1281,    # made even -> 1280
        )
        self.assertIn("x11grab", linux_cmd)
        self.assertIn(":99.0+0,0", linux_cmd)
        self.assertIn("30", linux_cmd)
        self.assertIn("libx264", linux_cmd)
        self.assertIn("yuv420p", linux_cmd)
        self.assertIn("+faststart", linux_cmd)
        self.assertIn("scale=1280:-2:flags=lanczos", linux_cmd)

        # Windows gdigrab locking VDD secondary display (\\.\DISPLAY2) with negative offset
        win_screens = [
            {"device": r"\\.\DISPLAY1", "primary": True, "x": 0, "y": 0, "width": 1024, "height": 768},
            {"device": r"\\.\DISPLAY2", "primary": False, "x": -1920, "y": 0, "width": 1920, "height": 1080},
        ]
        win_region = live_desktop_media.resolve_capture_region("display2", os_mode="windows", screens=win_screens)
        self.assertEqual(win_region["offset_x"], -1920)
        self.assertEqual(win_region["width"], 1920)
        self.assertEqual(win_region["height"], 1080)
        win_cmd = live_desktop_media.build_ffmpeg_record_cmd(
            r"C:\ci-win-desktop-cache\ffmpeg\ffmpeg.exe",
            r"C:\temp\out.mp4",
            os_mode="windows",
            region=win_region,
            fps=15,
            max_sec=20,
        )
        self.assertIn("gdigrab", win_cmd)
        self.assertIn("-offset_x", win_cmd)
        self.assertIn("-1920", win_cmd)
        self.assertIn("1920x1080", win_cmd)
        self.assertIn("desktop", win_cmd)
        self.assertIn("-t", win_cmd)
        self.assertIn("20", win_cmd)

        # Offline WebP and GIF transcode commands
        webp_cmd = live_desktop_media.build_ffmpeg_transcode_cmd("ffmpeg", "a.mp4", "a.webp", fmt="webp")
        self.assertIn("libwebp", webp_cmd)
        gif_cmd = live_desktop_media.build_ffmpeg_transcode_cmd("ffmpeg", "a.mp4", "a.gif", fmt="gif")
        self.assertTrue(any("palettegen" in arg and "paletteuse" in arg for arg in gif_cmd))

        # x11vnc command uses -passwdfile and -localhost (never plaintext password on CLI)
        vnc_cmd = live_desktop_media.build_x11vnc_cmd(display=":99", rfb_port=5900, passwd_file="/tmp/pw")
        self.assertIn("-localhost", vnc_cmd)
        self.assertIn("-passwdfile", vnc_cmd)
        self.assertNotIn("-passwd", vnc_cmd)
        self.assertIn("-ncache", vnc_cmd)

        # TightVNC display2 share command
        tvn_cmd = live_desktop_media.build_tightvnc_share_cmd("tvnserver.exe", display="display2")
        self.assertEqual(tvn_cmd, ["tvnserver.exe", "-controlapp", "-sharedisplay", "2"])

    def test_pillow_compare_collage_and_trajectory_overlay_and_wait_stable(self) -> None:
        before = _make_png((20, 30, 40))
        after = _make_png((20, 30, 40), rect=(20, 20, 100, 70))
        events = [
            {"action": "click", "x": 50, "y": 40, "ts_ms": 1000},
            {"action": "drag", "x": 20, "y": 20, "to_x": 120, "to_y": 60, "ts_ms": 1200},
        ]
        boxes = [{"x": 15, "y": 15, "w": 90, "h": 60, "label": "SubmitBtn"}]

        overlaid = live_desktop_media.render_debug_overlay(after, input_events=events, boxes=boxes)
        self.assertNotEqual(overlaid, after)
        im_ov = Image.open(io.BytesIO(overlaid))
        self.assertEqual(im_ov.size, (160, 90))

        # side_by_side collage
        sbs = live_desktop_media.compose_compare_collage(
            before, after, mode="side_by_side", title="PR #1", input_events=events, boxes=boxes
        )
        self.assertTrue(sbs["ok"])
        self.assertGreater(sbs["changed_pixel_ratio"], 0.1)
        self.assertEqual(sbs["width"], 160 * 2 + 6)

        # tri_diff collage
        tri = live_desktop_media.compose_compare_collage(before, after, mode="tri_diff", title="Regression")
        self.assertTrue(tri["ok"])
        self.assertEqual(tri["width"], 160 * 3 + 12)
        self.assertGreater(tri["mean_abs_diff"], 10.0)

        # wait_stable: converges when frames stabilize
        seq = [_make_png((10, 10, 10)), _make_png((200, 200, 200)), _make_png((200, 200, 200)), _make_png((200, 200, 200))]
        idx = {"i": 0}

        def _cap_converge() -> bytes:
            i = min(idx["i"], len(seq) - 1)
            idx["i"] += 1
            return seq[i]

        res_ok = live_desktop_media.desktop_wait_stable(
            _cap_converge, poll_ms=50, stable_ms=100, max_wait_ms=2000, mae_threshold=0.5
        )
        self.assertTrue(res_ok["converged"])
        self.assertEqual(res_ok["last_mae"], 0.0)

        # wait_stable: times out cleanly when frames keep changing
        toggle = {"n": 0}

        def _cap_flapping() -> bytes:
            toggle["n"] += 1
            return _make_png((0, 0, 0)) if toggle["n"] % 2 == 0 else _make_png((255, 255, 255))

        res_timeout = live_desktop_media.desktop_wait_stable(
            _cap_flapping, poll_ms=50, stable_ms=150, max_wait_ms=250, mae_threshold=0.5
        )
        self.assertFalse(res_timeout["converged"])
        self.assertGreater(res_timeout["last_mae"], 100.0)


class TestRecordingAndWebVncBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.novnc_dir = tempfile.TemporaryDirectory()
        with open(os.path.join(self.novnc_dir.name, "vnc.html"), "w", encoding="utf-8") as fh:
            fh.write("<html><body>noVNC Ready</body></html>")
        self.token = "bearer-secret-987654321"
        self.tunnel_url = "https://secret-unit-test.trycloudflare.com"
        self.state = live_desktop_bridge.BridgeState(
            workspace_dir=self.tmp.name,
            bearer_token=self.token,
            idle_timeout_sec=30,
            max_duration_sec=120,
            target_repo="example-org/sample-repo",
            target_token="ghp_secret_tok",
            os_mode="linux",
            enable_desktop=True,
            runner_label="ubuntu-24.04",
            run_id="777",
            tunnel_url=self.tunnel_url,
            novnc_dir=self.novnc_dir.name,
            vnc_idle_timeout_sec=600,
        )
        self.server = live_desktop_bridge.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            live_desktop_bridge.make_handler(self.state),
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.state.stop_vnc(reason="teardown")
        self.state.stop_active_recording()
        self.state.stop_all_apps()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()
        self.novnc_dir.cleanup()

    def _api(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {"Authorization": f"Bearer {self.token}"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def test_record_streaming_download_up_to_16mib_and_rejects_oversize(self) -> None:
        # 5 MiB file (> old 4 MiB limit, <= 16 MiB new streaming limit)
        rec_5m = "rec-5mib"
        p_5m = os.path.join(self.state.record_dir, f"{rec_5m}.mp4")
        data_5m = (b"MP4DATA!" * 128) * 5 * 1024  # 5 MiB
        with open(p_5m, "wb") as fh:
            fh.write(data_5m)
        self.state.recordings[rec_5m] = {
            "rec_id": rec_5m,
            "output_path": p_5m,
            "format": "mp4",
            "sha256": "deadbeef",
        }

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("GET", f"/record/download?rec_id={rec_5m}", headers={"Authorization": f"Bearer {self.token}"})
        resp = conn.getresponse()
        body = resp.read()
        ct = resp.getheader("Content-Type")
        sha_hdr = resp.getheader("X-Content-SHA256")
        conn.close()

        self.assertEqual(resp.status, 200)
        self.assertEqual(ct, "video/mp4")
        self.assertEqual(sha_hdr, "deadbeef")
        self.assertEqual(len(body), 5 * 1024 * 1024)
        self.assertEqual(body[:16], data_5m[:16])

        # 16 MiB + 1 byte must be rejected with HTTP 400
        rec_big = "rec-over-16mib"
        p_big = os.path.join(self.state.record_dir, f"{rec_big}.mp4")
        with open(p_big, "wb") as fh:
            fh.seek(live_desktop_media.MAX_RECORD_DOWNLOAD_BYTES)
            fh.write(b"\x00")
        self.state.recordings[rec_big] = {
            "rec_id": rec_big,
            "output_path": p_big,
            "format": "mp4",
            "sha256": "toobig",
        }
        code, err_obj = self._api("GET", f"/record/download?rec_id={rec_big}")
        self.assertEqual(code, 400)
        self.assertFalse(err_obj["ok"])
        self.assertIn("16 MiB", err_obj["error"])

    def test_vnc_otk_single_use_httponly_cookie_and_ws_bridge(self) -> None:
        # Spin up a tiny loopback TCP echo server standing in for x11vnc/tvnserver
        tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp_srv.bind(("127.0.0.1", 0))
        tcp_srv.listen(2)
        vnc_port = tcp_srv.getsockname()[1]
        self.state.vnc_port = vnc_port

        def _fake_vnc_tcp() -> None:
            try:
                cli, _ = tcp_srv.accept()
                with cli:
                    cli.sendall(b"RFB 003.008\n")
                    data = cli.recv(1024)
                    if data:
                        cli.sendall(b"ACK:" + data)
            except OSError:
                pass

        t_tcp = threading.Thread(target=_fake_vnc_tcp, daemon=True)
        t_tcp.start()

        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.pid = 43210

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.object(self.state, "_start_vnc_backend", return_value=fake_proc), \
             contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code, start_res = self._api("POST", "/vnc/start", {"owner": "human:pengjiaxusz", "lease_ttl_sec": 1200})

        self.assertEqual(code, 200)
        self.assertTrue(start_res["ok"])
        self.assertEqual(start_res["lease_owner"], "human:pengjiaxusz")
        login_url = start_res["login_url"]
        self.assertTrue(login_url.startswith(self.tunnel_url + "/vnc/login?otk="))
        otk = login_url.split("otk=", 1)[1]
        self.assertGreaterEqual(len(otk), 32)

        # Unauthenticated /vnc/vnc.html must return 403
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/vnc/vnc.html")
        r_unauth = conn.getresponse()
        r_unauth.read()
        self.assertEqual(r_unauth.status, 403)

        # First OTK consumption -> 302 + HttpOnly; Secure; SameSite=Strict; Path=/vnc cookie
        conn.request("GET", f"/vnc/login?otk={otk}")
        r_login = conn.getresponse()
        r_login.read()
        set_cookie = r_login.getheader("Set-Cookie") or ""
        location = r_login.getheader("Location") or ""
        self.assertEqual(r_login.status, 302)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertIn("Path=/vnc", set_cookie)
        self.assertIn("/vnc/vnc.html", location)
        cookie_kv = set_cookie.split(";", 1)[0]
        session_val = cookie_kv.split("=", 1)[1]

        # Reusing the same OTK must fail with 403 (burn-after-reading)
        conn.request("GET", f"/vnc/login?otk={otk}")
        r_replay = conn.getresponse()
        r_replay.read()
        self.assertEqual(r_replay.status, 403)

        # Valid Cookie grants access to noVNC static HTML
        conn.request("GET", "/vnc/vnc.html", headers={"Cookie": cookie_kv})
        r_html = conn.getresponse()
        html_body = r_html.read().decode("utf-8")
        self.assertEqual(r_html.status, 200)
        self.assertIn("noVNC Ready", html_body)

        # Path traversal attempt must fail with 404
        conn.request("GET", "/vnc/../../etc/passwd", headers={"Cookie": cookie_kv})
        r_trav = conn.getresponse()
        r_trav.read()
        self.assertEqual(r_trav.status, 404)
        conn.close()

        # Real RFC 6455 WebSocket upgrade & bidirectional frame exchange over /vnc/ws
        ws_sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
            req_str = (
                "GET /vnc/ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Protocol: binary\r\n"
                f"Cookie: {cookie_kv}\r\n\r\n"
            )
            ws_sock.sendall(req_str.encode("ascii"))
            raw_hdr = b""
            while b"\r\n\r\n" not in raw_hdr:
                raw_hdr += ws_sock.recv(4096)
            hdr_part, rest = raw_hdr.split(b"\r\n\r\n", 1)
            self.assertIn(b"101 Switching Protocols", hdr_part)
            self.assertIn(live_desktop_media.compute_ws_accept(ws_key).encode("ascii"), hdr_part)

            buf = bytearray(rest)
            while True:
                frames = live_desktop_media.decode_ws_frames(buf)
                if frames:
                    self.assertEqual(frames[0], (0x2, b"RFB 003.008\n"))
                    break
                buf.extend(ws_sock.recv(4096))

            ws_sock.sendall(_encode_masked_client_frame(b"HELLO_VNC"))
            while True:
                frames = live_desktop_media.decode_ws_frames(buf)
                if frames:
                    self.assertEqual(frames[0], (0x2, b"ACK:HELLO_VNC"))
                    break
                buf.extend(ws_sock.recv(4096))
        finally:
            ws_sock.close()
            tcp_srv.close()

        # Zero-leak verification: neither stdout nor stderr leaked tunnel_url, otk, cookie, or bearer token
        combined_logs = out_buf.getvalue() + err_buf.getvalue()
        for secret in (self.tunnel_url, otk, session_val, self.token):
            self.assertNotIn(secret, combined_logs)

    def test_watchdog_and_reclaim_protect_active_vnc_ws_and_reclaim_idle_vnc(self) -> None:
        self.state.idle_timeout_sec = 2
        self.state.max_duration_sec = 120
        self.state.vnc_idle_timeout_sec = 10
        self.state.pool_acquire({"owner": "human:pengjiaxusz", "lease_ttl_sec": 5})

        # Simulate active VNC WebSocket connection with recent human input
        fake_sock = mock.MagicMock()
        stop_ev = threading.Event()
        with self.state.lock:
            self.state.vnc_running = True
            self.state.vnc_last_activity_at = time.time()
            self.state.lease_expires_at = int(time.time() - 5)  # already past expiry!
            self.state.last_activity_at = time.time() - 10      # already past idle!
        self.state.register_vnc_ws(fake_sock, stop_ev)

        # reclaim_expired_lease_if_needed MUST NOT reclaim while VNC WS is active
        self.assertFalse(self.state.reclaim_expired_lease_if_needed())
        self.assertEqual(self.state.pool_state, "leased")
        self.assertTrue(self.state.vnc_running)

        # Watchdog MUST pause idle shutdown and auto-extend lease_expires_at
        old_exp = self.state.lease_expires_at
        t_wd = live_desktop_bridge.start_watchdog(self.state, check_interval=0.05)
        time.sleep(0.2)
        self.assertFalse(self.state.shutdown_event.is_set())
        self.assertGreater(self.state.lease_expires_at, old_exp + 100)

        # Now simulate VNC inactivity past vnc_idle_timeout_sec -> watchdog auto-stops VNC
        with self.state.lock:
            self.state.vnc_last_activity_at = time.time() - 20
        time.sleep(0.2)
        self.assertFalse(self.state.vnc_running)
        self.state.request_shutdown("test_done")
        t_wd.join(timeout=2)

    def test_pool_release_destroys_vnc_process_ws_otks_and_cookies(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.pid = 54321

        with mock.patch.object(self.state, "_start_vnc_backend", return_value=fake_proc):
            code, start_res = self._api("POST", "/vnc/start", {"owner": "human:pengjiaxusz"})
        self.assertEqual(code, 200)
        otk = start_res["login_url"].split("otk=", 1)[1]

        # Consume OTK to mint an HttpOnly session cookie, plus mint a second unused OTK and register a WS socket
        session_tok = self.state.vnc_consume_otk(otk)
        self.assertIsNotNone(session_tok)
        self.state.vnc_otks["unused-otk-xyz"] = {"expires_at": time.time() + 300}
        fake_sock = mock.MagicMock()
        stop_ev = threading.Event()
        self.state.register_vnc_ws(fake_sock, stop_ev)

        with mock.patch.object(live_desktop_bridge, "_terminate_process_tree") as mock_kill:
            rel_code, rel_res = self._api("POST", "/pool/release", {"owner": "human:pengjiaxusz", "clean": False})
        self.assertEqual(rel_code, 200)
        self.assertTrue(rel_res["ok"])
        mock_kill.assert_called_once_with(fake_proc)
        self.assertTrue(stop_ev.is_set())
        fake_sock.close.assert_called()
        self.assertFalse(self.state.vnc_running)
        self.assertEqual(len(self.state.vnc_otks), 0)
        self.assertEqual(len(self.state.vnc_sessions), 0)
        self.assertEqual(len(self.state.vnc_ws_connections), 0)

        # Old cookie must now be rejected with 403
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/vnc/vnc.html", headers={"Cookie": f"vnc_session={session_tok}"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 403)

    def test_relay_downgrade_explicit_error_on_bridge_and_client(self) -> None:
        # Bridge without cloudflared tunnel must return clear actionable error
        self.state.tunnel_url = ""
        self.state.ensure_tunnel_fn = None
        code, res = self._api("POST", "/vnc/start", {"owner": "human:pengjiaxusz"})
        self.assertEqual(code, 500)
        self.assertFalse(res["ok"])
        self.assertIn("cloudflared", res["error"])
        self.assertIn("github-relay", res["error"])

        # Client CLI when cloudflared_blocked=True must fail fast with clear fallback guidance
        blocked_hs = {
            "run_id": "777",
            "transport": "cloudflared",
            "cloudflared_blocked": True,
            "relay_fallback": True,
            "registry_repo": "example-org/sample-repo",
            "url": "https://blocked.trycloudflare.com",
            "token": "tok",
        }
        out_buf = io.StringIO()
        with mock.patch.object(live_desktop_client, "load_gh_token", return_value="ghp_test"), \
             mock.patch.object(live_desktop_client, "load_cached_handshake", return_value=blocked_hs), \
             contextlib.redirect_stdout(out_buf):
            rc = live_desktop_client.main(
                ["--repo", "example-org/sample-repo", "--run-id", "777", "vnc", "start", "--owner", "human:pengjiaxusz"]
            )
        self.assertEqual(rc, 1)
        cli_out = json.loads(out_buf.getvalue())
        self.assertFalse(cli_out["ok"])
        self.assertIn("github-relay", cli_out["error"])
        self.assertIn("screenshot", cli_out["error"])

    def test_provisioning_scripts_and_workflow_guardrails(self) -> None:
        with open(os.path.join(SCRIPTS_DIR, "setup_linux_desktop.sh"), encoding="utf-8") as fh:
            linux_sh = fh.read()
        for tok in ("x11vnc", "novnc", "python3-websockify", "python3-pil", "ffmpeg", "LIVE_DESKTOP_NOVNC_DIR"):
            self.assertIn(tok, linux_sh)

        with open(os.path.join(SCRIPTS_DIR, "setup_win_desktop.ps1"), encoding="utf-8") as fh:
            win_ps1 = fh.read()
        for tok in ("ffmpeg-release-essentials.7z", "pillow", "tightvnc", "SERVER_REGISTER_AS_SERVICE=0", "noVNC", "LIVE_DESKTOP_NOVNC_DIR"):
            self.assertIn(tok, win_ps1)

        with open(os.path.join(WORKFLOWS_DIR, "live-desktop.yml"), encoding="utf-8") as fh:
            wf = fh.read()
        self.assertIn("win-desktop-toolkit-v2", wf)
        self.assertIn("2.107.0", wf)
        self.assertIn("linux-desktop-toolkit-v1", wf)


if __name__ == "__main__":
    unittest.main()
