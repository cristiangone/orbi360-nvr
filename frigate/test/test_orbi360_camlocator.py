import unittest

from ruamel.yaml import YAML

from frigate.orbi360 import camlocator

# arp-scan of the lab on 2026-10-09: every Xiongmai camera also answers the
# factory address .10, the kitchen camera has two leases and the Wi-Fi
# repeater has its own address
ARP = """Interface: eth0, type: EN10MB, MAC: bc:24:11:00:00:01, IPv4: 192.168.1.241
Starting arp-scan 1.10.0 with 256 hosts (https://github.com/royhills/arp-scan)
192.168.1.5\tdc:29:19:e0:38:2f\tAltoBeam (Xiamen) Technology Ltd, Co.
192.168.1.6\tb4:fb:e3:37:3f:3d\tAltoBeam (China) Inc.
192.168.1.10\tdc:29:19:e0:2b:fc\tAltoBeam (Xiamen) Technology Ltd, Co. (DUP: 2)
192.168.1.10\tdc:29:19:e0:38:2f\tAltoBeam (Xiamen) Technology Ltd, Co. (DUP: 3)
192.168.1.10\tdc:29:19:e0:38:d0\tAltoBeam (Xiamen) Technology Ltd, Co. (DUP: 4)
192.168.1.11\tdc:29:19:e0:2b:fc\tAltoBeam (Xiamen) Technology Ltd, Co.
192.168.1.31\t10:27:f5:09:a5:67\tTP-Link Corporation Limited
192.168.1.103\tb4:fb:e3:37:3f:3d\tAltoBeam (China) Inc.
192.168.1.213\tdc:29:19:e0:38:d0\tAltoBeam (Xiamen) Technology Ltd, Co. (DUP: 2)

9 packets received by filter, 0 packets dropped by kernel
"""

CONFIG = """cameras:
  entrada:
    ffmpeg:
      inputs:
        - path: rtsp://127.0.0.1:8554/entrada
          roles: [record]
  salida_pieza:
    ffmpeg:
      inputs:
        - path: rtsp://admin:{FRIGATE_RTSP_PASSWORD}@192.168.1.12:554/0/av0
          roles: [record]
go2rtc:
  streams:
    sala_gym:
      - rtsp://192.168.1.5:554/user=admin&password={FRIGATE_RTSP_PASSWORD}&channel=1&stream=0.sdp
    sala_gym_sub:
      - rtsp://192.168.1.5:554/user=admin&password={FRIGATE_RTSP_PASSWORD}&channel=1&stream=1.sdp
    cocina:
      - rtsp://192.168.1.6:554/user=admin&password={FRIGATE_RTSP_PASSWORD}&channel=1&stream=0.sdp
    quincho:
      - rtsp://192.168.1.11:554/user=admin&password={FRIGATE_RTSP_PASSWORD}&channel=1&stream=0.sdp
    entrada:
      - rtsp://192.168.1.10:554/user=admin&password={FRIGATE_RTSP_PASSWORD}&channel=1&stream=0.sdp
    entrada_sub:
      - rtsp://192.168.1.10:554/user=admin&password={FRIGATE_RTSP_PASSWORD}&channel=1&stream=1.sdp
"""


# addresses with RTSP open in the lab
RTSP = {"192.168.1.5", "192.168.1.6", "192.168.1.11", "192.168.1.103", "192.168.1.213"}


def empty_state():
    return {
        "cameras": {},
        "discovered": {},
        "ignored": [],
        "events": [],
        "last_scan": None,
    }


def load_cfg(text=CONFIG):
    return YAML().load(text)


class TestParsing(unittest.TestCase):
    def test_parse_arp_scan(self):
        entries = camlocator.parse_arp_scan(ARP)
        self.assertEqual(len(entries), 9)
        self.assertIn(
            (
                "192.168.1.10",
                "dc:29:19:e0:38:d0",
                "AltoBeam (Xiamen) Technology Ltd, Co.",
            ),
            entries,
        )

    def test_camera_hosts(self):
        hosts = camlocator.camera_hosts(load_cfg())
        self.assertEqual(hosts["sala_gym"], {"192.168.1.5"})
        self.assertEqual(hosts["entrada"], {"192.168.1.10"})
        self.assertEqual(hosts["salida_pieza"], {"192.168.1.12"})
        self.assertNotIn("127.0.0.1", set().union(*hosts.values()))

    def test_camera_urls(self):
        urls = camlocator.camera_urls(load_cfg())
        # the main stream is checked, not the substream
        self.assertTrue(urls[("sala_gym", "192.168.1.5")].endswith("stream=0.sdp"))
        self.assertEqual(
            urls[("salida_pieza", "192.168.1.12")],
            "rtsp://admin:{FRIGATE_RTSP_PASSWORD}@192.168.1.12:554/0/av0",
        )
        self.assertNotIn(("entrada", "127.0.0.1"), urls)


class TestLocate(unittest.TestCase):
    def setUp(self):
        self.entries = camlocator.parse_arp_scan(ARP)
        self.hosts = camlocator.camera_hosts(load_cfg())

    def test_learns_macs_but_never_from_the_factory_address(self):
        state = empty_state()
        moves, _ = camlocator.locate(
            state, self.hosts, self.entries, 100, probe=lambda ip: ip in RTSP
        )
        cams = state["cameras"]
        self.assertEqual(moves, {})
        self.assertEqual(cams["sala_gym"]["mac"], "dc:29:19:e0:38:2f")
        self.assertEqual(cams["cocina"]["status"], "ok")
        # .10 is answered by three cameras: no MAC is learned from it
        self.assertNotIn("mac", cams["entrada"])
        self.assertEqual(cams["entrada"]["status"], "factory_ip")
        self.assertEqual(cams["salida_pieza"]["status"], "not_seen")

    def test_follows_a_camera_that_moved(self):
        state = empty_state()
        state["cameras"]["entrada"] = {"mac": "dc:29:19:e0:38:d0"}
        moves, messages = camlocator.locate(
            state,
            self.hosts,
            self.entries,
            100,
            probe=lambda ip: ip == "192.168.1.213",
        )
        self.assertEqual(moves, {"entrada": ("192.168.1.10", "192.168.1.213")})
        self.assertEqual(state["cameras"]["entrada"]["status"], "moved")
        self.assertIn("192.168.1.213", messages[0])

    def test_two_own_leases_are_not_a_move(self):
        state = empty_state()
        camlocator.locate(
            state, self.hosts, self.entries, 100, probe=lambda ip: ip in RTSP
        )
        moves, _ = camlocator.locate(
            state, self.hosts, self.entries, 200, probe=lambda ip: False
        )
        self.assertNotIn("cocina", moves)

    def test_detects_new_cameras_once(self):
        entries = self.entries + [("192.168.1.40", "aa:bb:cc:00:11:22", "Hikvision")]
        state = empty_state()
        rtsp = {"192.168.1.40", "192.168.1.103"}
        _, messages = camlocator.locate(
            state, self.hosts, entries, 100, probe=lambda ip: ip in rtsp
        )
        self.assertIn("aa:bb:cc:00:11:22", state["discovered"])
        # the repeater has no RTSP; the kitchen's second lease belongs to a known camera
        self.assertNotIn("10:27:f5:09:a5:67", state["discovered"])
        self.assertNotIn("b4:fb:e3:37:3f:3d", state["discovered"])
        # "entrada" is configured on the shared factory alias, so the camera at
        # its own lease .213 is reported too: that is the address to use
        self.assertEqual(
            state["discovered"]["dc:29:19:e0:38:d0"]["ip"], "192.168.1.213"
        )
        self.assertEqual(sum("nueva" in m for m in messages), 2)
        _, messages = camlocator.locate(
            state, self.hosts, entries, 200, probe=lambda ip: ip in rtsp
        )
        self.assertEqual(messages, [])
        state["ignored"].append("aa:bb:cc:00:11:22")
        camlocator.locate(state, self.hosts, entries, 300, probe=lambda ip: ip in rtsp)
        self.assertNotIn("aa:bb:cc:00:11:22", state["discovered"])

    def test_reports_a_camera_answering_the_factory_alias(self):
        # 2026-10-12: a new camera answered .10 and its own lease .37, but RTSP
        # did not open at .37 within the probe
        entries = self.entries + [
            ("192.168.1.10", "10:65:19:0a:d2:fe", ""),
            ("192.168.1.37", "10:65:19:0a:d2:fe", ""),
        ]
        state = empty_state()
        camlocator.locate(state, self.hosts, entries, 100, probe=lambda ip: ip in RTSP)
        self.assertEqual(state["discovered"]["10:65:19:0a:d2:fe"]["ip"], "192.168.1.37")

    def test_forgets_cameras_removed_from_config(self):
        state = empty_state()
        state["cameras"]["vieja"] = {"mac": "00:11:22:33:44:55"}
        camlocator.locate(state, self.hosts, self.entries, 100, probe=lambda ip: False)
        self.assertNotIn("vieja", state["cameras"])

    def test_never_learns_a_vm_or_a_device_without_rtsp(self):
        # 2026-10-09: a Proxmox container held the camera's old address .213 and a
        # Xiaomi gadget took .17; an older version learned both as the cameras
        hosts = {"entrada": {"192.168.1.213"}, "pieza_principal": {"192.168.1.17"}}
        entries = [
            ("192.168.1.213", "bc:24:11:c3:51:e2", ""),
            ("192.168.1.17", "44:23:7c:75:35:4b", "Beijing Xiaomi"),
        ]
        state = empty_state()
        state["cameras"]["entrada"] = {"mac": "bc:24:11:c3:51:e2"}
        camlocator.locate(
            state, hosts, entries, 100, probe=lambda ip: ip == "192.168.1.213"
        )
        self.assertNotIn("mac", state["cameras"]["entrada"])
        self.assertNotIn("mac", state["cameras"]["pieza_principal"])
        self.assertEqual(state["discovered"], {})

    def test_learns_only_when_the_camera_stream_answers(self):
        # 2026-10-11: with Salida Pieza off, an Amazon device got .12 and had
        # port 554 open; only the camera's own URL tells them apart
        hosts = {"salida_pieza": {"192.168.1.12"}}
        entries = [("192.168.1.12", "fc:a1:83:db:84:3f", "Amazon Technologies Inc.")]
        state = empty_state()
        camlocator.locate(
            state,
            hosts,
            entries,
            100,
            probe=lambda ip: True,
            verify=lambda name, ip: False,
        )
        self.assertNotIn("mac", state["cameras"]["salida_pieza"])
        self.assertEqual(state["cameras"]["salida_pieza"]["status"], "not_seen")
        camlocator.locate(
            state,
            hosts,
            entries,
            200,
            probe=lambda ip: True,
            verify=lambda name, ip: name == "salida_pieza",
        )
        self.assertEqual(state["cameras"]["salida_pieza"]["mac"], "fc:a1:83:db:84:3f")

    def test_drops_stale_new_camera_reports(self):
        # an older version reported the Entrada camera at the factory address
        state = empty_state()
        state["discovered"]["dc:29:19:e0:38:d0"] = {
            "ip": "192.168.1.10",
            "first_seen": 1,
            "last_seen": 1,
        }
        hosts = {"entrada": {"192.168.1.213"}}
        entries = [
            ("192.168.1.213", "bc:24:11:c3:51:e2", ""),
            ("192.168.1.213", "dc:29:19:e0:38:d0", "AltoBeam"),
            ("192.168.1.10", "dc:29:19:e0:38:d0", "AltoBeam"),
        ]
        camlocator.locate(state, hosts, entries, 100, probe=lambda ip: True)
        self.assertEqual(state["discovered"], {})
        self.assertEqual(state["cameras"]["entrada"]["status"], "shared_ip")

    def test_assign_by_hand(self):
        state = empty_state()
        state["discovered"]["dc:29:19:e0:38:d0"] = {"ip": "192.168.1.10"}
        state["cameras"]["salida_pieza"] = {"mac": "dc:29:19:e0:38:d0"}
        camlocator.assign(state, "entrada", "DC:29:19:E0:38:D0")
        self.assertEqual(state["cameras"]["entrada"]["mac"], "dc:29:19:e0:38:d0")
        self.assertNotIn("mac", state["cameras"]["salida_pieza"])
        self.assertEqual(state["discovered"], {})
        with self.assertRaises(ValueError):
            camlocator.assign(state, "entrada", "bc:24:11:c3:51:e2")
        with self.assertRaises(ValueError):
            camlocator.assign(state, "entrada", "no-es-mac")
        # a camera with its MAC set by hand follows it to a new address
        hosts = {"entrada": {"192.168.1.213"}}
        entries = [("192.168.1.30", "dc:29:19:e0:38:d0", "AltoBeam")]
        moves, _ = camlocator.locate(
            state, hosts, entries, 100, probe=lambda ip: ip == "192.168.1.30"
        )
        self.assertEqual(moves, {"entrada": ("192.168.1.213", "192.168.1.30")})

    def test_never_moves_a_camera_to_an_address_without_video(self):
        state = empty_state()
        state["cameras"]["entrada"] = {"mac": "dc:29:19:e0:38:d0"}
        moves, _ = camlocator.locate(
            state, self.hosts, self.entries, 100, probe=lambda ip: False
        )
        self.assertEqual(moves, {})
        self.assertEqual(state["cameras"]["entrada"]["status"], "shared_ip")

    def test_repeater_mac_is_never_learned_or_followed(self):
        # arp-scan on 2026-10-13: the TP-Link repeater puts its MAC on every
        # device behind it; a camera added at .111 got the repeater's MAC and
        # the locator moved it to .31 (the repeater itself)
        rep = "10:27:f5:09:a5:67"
        entries = [
            ("192.168.1.31", rep, "TP-Link Corporation Limited"),
            ("192.168.1.10", rep, "TP-Link Corporation Limited"),
            ("192.168.1.111", rep, "TP-Link Corporation Limited"),
            ("192.168.1.100", rep, "TP-Link Corporation Limited"),
            ("192.168.1.102", rep, "TP-Link Corporation Limited"),
        ]
        hosts = {"patio_pieza": {"192.168.1.111"}}
        video = {"192.168.1.111", "192.168.1.102"}
        state = empty_state()
        state["cameras"]["patio_pieza"] = {"mac": rep}
        moves, messages = camlocator.locate(
            state, hosts, entries, 100, probe=lambda ip: ip in video
        )
        cam = state["cameras"]["patio_pieza"]
        self.assertEqual(moves, {})
        self.assertNotIn("mac", cam)
        self.assertEqual(cam["status"], "bridged")
        self.assertEqual(state["bridged"], [rep])
        # the other camera behind the repeater is reported by address
        self.assertEqual(list(state["discovered"]), [f"{rep}@192.168.1.102"])
        self.assertTrue(state["discovered"][f"{rep}@192.168.1.102"]["bridged"])
        self.assertEqual(sum("repetidor" in m for m in messages), 1)
        # remembered even when the repeater answers a single address later
        camlocator.locate(
            state, hosts, [("192.168.1.111", rep, "")], 200, probe=lambda ip: True
        )
        self.assertNotIn("mac", state["cameras"]["patio_pieza"])

    def test_forget(self):
        state = empty_state()
        state["cameras"]["pieza_principal"] = {"mac": "44:23:7c:75:35:4b"}
        self.assertEqual(
            camlocator.forget(state, ["pieza_principal", "nada"]), ["pieza_principal"]
        )
        self.assertNotIn("mac", state["cameras"]["pieza_principal"])


class TestApplyMoves(unittest.TestCase):
    def test_rewrites_only_the_moved_camera(self):
        cfg = load_cfg()
        direct = camlocator.apply_moves(
            cfg,
            {
                "entrada": ("192.168.1.10", "192.168.1.213"),
                "salida_pieza": ("192.168.1.12", "192.168.1.26"),
            },
        )
        streams = cfg["go2rtc"]["streams"]
        self.assertTrue(streams["entrada"][0].startswith("rtsp://192.168.1.213:554/"))
        self.assertTrue(
            streams["entrada_sub"][0].startswith("rtsp://192.168.1.213:554/")
        )
        self.assertTrue(streams["sala_gym"][0].startswith("rtsp://192.168.1.5:554/"))
        self.assertIn("{FRIGATE_RTSP_PASSWORD}", streams["entrada"][0])
        path = cfg["cameras"]["salida_pieza"]["ffmpeg"]["inputs"][0]["path"]
        self.assertEqual(
            path, "rtsp://admin:{FRIGATE_RTSP_PASSWORD}@192.168.1.26:554/0/av0"
        )
        self.assertTrue(direct)

    def test_does_not_touch_longer_addresses(self):
        self.assertEqual(
            camlocator._replace_ip(
                "rtsp://192.168.1.101:554/x", "192.168.1.10", "192.168.1.9"
            ),
            "rtsp://192.168.1.101:554/x",
        )


class TestPinDetectSizes(unittest.TestCase):
    def cam(self, detect=None):
        cam = {
            "ffmpeg": {
                "inputs": [
                    {"path": "rtsp://127.0.0.1:8554/x", "roles": ["record"]},
                    {"path": "rtsp://127.0.0.1:8554/x_sub", "roles": ["detect"]},
                ]
            }
        }
        if detect is not None:
            cam["detect"] = detect
        return cam

    def test_pins_cameras_that_serve_video(self):
        cfg = {"cameras": {"a": self.cam(), "b": self.cam({"enabled": True})}}
        seen = []

        def size_of(cam):
            seen.append(camlocator.detect_path(cam))
            return (704, 480)

        pinned = camlocator.pin_detect_sizes(cfg, size_of)
        self.assertEqual(pinned, ["a 704x480", "b 704x480"])
        self.assertEqual(cfg["cameras"]["a"]["detect"], {"width": 704, "height": 480})
        self.assertEqual(
            cfg["cameras"]["b"]["detect"],
            {"enabled": True, "width": 704, "height": 480},
        )
        self.assertEqual(seen, ["rtsp://127.0.0.1:8554/x_sub"] * 2)

    def test_leaves_pinned_and_down_cameras_alone(self):
        cfg = {
            "cameras": {
                "fixed": self.cam({"width": 640, "height": 720}),
                "down": self.cam(),
            }
        }
        pinned = camlocator.pin_detect_sizes(cfg, lambda cam: None)
        self.assertEqual(pinned, [])
        self.assertEqual(
            cfg["cameras"]["fixed"]["detect"], {"width": 640, "height": 720}
        )
        self.assertNotIn("detect", cfg["cameras"]["down"])


if __name__ == "__main__":
    unittest.main()
