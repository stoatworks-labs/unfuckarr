"""The service verdicts the UI shows, and what a scan says when it cannot start.

Live, 2026-12-18: Sonarr and Radarr restarted without their tailnet addresses.
Two scans aborted with only "no library could be enumerated", while the
header went on saying both services were fine, because their verdicts were
taken at startup and on a settings save and never again.
"""

from __future__ import annotations

import threading

from unfuckarr import scanner as scanner_mod
from unfuckarr import service as service_mod
from unfuckarr.remediation import Remediator
from unfuckarr.scanner import Scanner
from unfuckarr.state import state


def test_an_aborted_enumeration_names_what_failed(settings, monkeypatch):
    monkeypatch.setattr(scanner_mod, "collect_library", lambda s: (
        [], ["sonarr: sonarr unreachable: timed out",
             "radarr: radarr unreachable: timed out"]))
    sc = Scanner(lambda: settings, Remediator(lambda: settings))

    out = sc.run("manual")

    assert out["aborted"].startswith("no library could be enumerated: ")
    assert "sonarr unreachable" in out["aborted"]
    assert "radarr unreachable" in out["aborted"]
    assert state.scan.aborted == out["aborted"]


def test_every_scan_rechecks_the_services_first(settings, monkeypatch):
    svc = service_mod.Service()
    order: list[str] = []
    done = threading.Event()

    monkeypatch.setattr(svc, "refresh_services",
                        lambda: order.append("services") or {})

    def fake_run(**kw):
        order.append("scan")
        done.set()
        return {}

    monkeypatch.setattr(svc.scanner, "run", fake_run)

    assert svc.start_scan("manual")
    assert done.wait(5)
    svc._scan_thread.join(5)
    assert order == ["services", "scan"]


def test_a_failing_service_check_does_not_stop_the_scan(settings, monkeypatch):
    svc = service_mod.Service()
    done = threading.Event()

    def boom():
        raise RuntimeError("no network")

    monkeypatch.setattr(svc, "refresh_services", boom)
    monkeypatch.setattr(svc.scanner, "run", lambda **kw: done.set() or {})

    assert svc.start_scan("manual")
    assert done.wait(5)
    svc._scan_thread.join(5)


def test_an_unreachable_arr_shows_as_down(settings, monkeypatch):
    settings.sonarr.enabled, settings.sonarr.url = True, "http://sonarr.invalid"
    settings.radarr.enabled, settings.radarr.url = False, ""
    settings.emby.enabled = False
    timeouts: list[float] = []

    def ping(self):
        timeouts.append(self.timeout)
        raise service_mod.ArrError("sonarr unreachable: timed out")

    monkeypatch.setattr(service_mod.ArrClient, "ping", ping)

    out = service_mod.Service().refresh_services()

    assert out["sonarr"] == {"configured": True, "ok": False,
                             "error": "sonarr unreachable: timed out"}
    assert state.services["sonarr"]["ok"] is False
    assert timeouts == [service_mod.SERVICE_PING_TIMEOUT]
