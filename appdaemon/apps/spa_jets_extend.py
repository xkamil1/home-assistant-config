"""Prodlouzeni behu trysek virivky (Balboa SPS21X2) - 2026-12-04.

Balboa vypina jet pumpu po 15 minutach behu. Tato appka ji po takovem timeoutu znovu zapne,
nejvyse (max_runs - 1) krat, takze pumpa bezi max_runs x 15 minut (vychozi 4 = 1 hodina).

Rozliseni timeoutu od rucniho vypnuti: podle delky behu.
  beh ~ timeout_min (+- tolerance_s)  -> timeout Balboa -> zapnout znovu (pokud neni vycerpany limit)
  jakakoli jina delka                 -> vypnuto na panelu / v HA / minutovy proplach filtrace -> konec

Kazda pumpa se hlida samostatne. Appka pumpu nikdy nezapne sama od sebe - jen po timeoutu
behu, ktery nekdo spustil (panel nebo HA).
"""

import datetime as dt
import time

import appdaemon.plugins.hass.hassapi as hass

DEFAULT_PUMPS = ["fan.sps21x2_pump_1", "fan.sps21x2_pump_2"]


class SpaJetsExtend(hass.Hass):

    def initialize(self):
        self.pumps = self.args.get("pumps", DEFAULT_PUMPS)
        self.max_runs = int(self.args.get("max_runs", 4))
        self.timeout_s = float(self.args.get("timeout_min", 15)) * 60
        self.tolerance_s = float(self.args.get("tolerance_s", 20))
        self.restart_delay_s = float(self.args.get("restart_delay_s", 2))
        self.verify_delay_s = float(self.args.get("verify_delay_s", 15))
        self.dry_run = bool(self.args.get("dry_run", False))

        # stav na pumpu: on_since (monotonic), runs (pocet behu v serii), pending (cekame na nas restart)
        self.st = {}
        for pump in self.pumps:
            self.st[pump] = {"on_since": None, "runs": 0, "pending": False}
            if self.get_state(pump) == "on":
                age = self._age_s(pump)
                self.st[pump]["on_since"] = time.monotonic() - age
                self.st[pump]["runs"] = 1
                self.log(f"{pump}: pri startu appky uz bezi {age / 60:.1f} min, beru jako beh 1/{self.max_runs}")
            self.listen_state(self.on_change, pump)

        self.log(f"SpaJetsExtend: pumpy={self.pumps}, max_runs={self.max_runs}, "
                 f"timeout={self.timeout_s / 60:.0f} min +-{self.tolerance_s:.0f} s, dry_run={self.dry_run}")

    def _age_s(self, pump):
        """Jak dlouho je entita v aktualnim stavu (s); 0 kdyz to nejde zjistit."""
        try:
            lc = self.get_state(pump, attribute="last_changed")
            t = dt.datetime.fromisoformat(str(lc).replace("Z", "+00:00"))
            return max(0.0, (dt.datetime.now(dt.timezone.utc) - t).total_seconds())
        except Exception as e:  # noqa: BLE001
            self.log(f"{pump}: last_changed nejde precist ({e}), pocitam od ted", level="WARNING")
            return 0.0

    def on_change(self, entity, attribute, old, new, kwargs):
        if new == old:
            return
        s = self.st[entity]

        if new == "on":
            s["on_since"] = time.monotonic()
            if s["pending"]:
                s["pending"] = False
                self.log(f"{entity}: bezi dal, beh {s['runs']}/{self.max_runs}")
            else:
                s["runs"] = 1
                self.log(f"{entity}: zapnuto, beh 1/{self.max_runs}")
            return

        if new != "off":
            # unavailable / unknown: nevime, co se deje -> serii ukoncit, nic nezapinat
            if s["runs"] or s["pending"]:
                self.log(f"{entity}: stav '{new}', serie ukoncena", level="WARNING")
            self._reset(entity)
            return

        # new == "off"
        if old != "on" or s["on_since"] is None:
            self._reset(entity)
            return

        ran = time.monotonic() - s["on_since"]
        s["on_since"] = None
        is_timeout = abs(ran - self.timeout_s) <= self.tolerance_s

        if not is_timeout:
            self.log(f"{entity}: vypnuto po {ran / 60:.1f} min (ne timeout) -> konec serie")
            self._reset(entity)
            return

        if s["runs"] >= self.max_runs:
            self.log(f"{entity}: timeout po behu {s['runs']}/{self.max_runs} -> limit vycerpan, zustava vypnuto")
            self._reset(entity)
            return

        s["runs"] += 1
        s["pending"] = True
        self.log(f"{entity}: timeout po {ran / 60:.2f} min -> zapinam znovu (beh {s['runs']}/{self.max_runs})")
        self.run_in(self.restart, self.restart_delay_s, pump=entity, attempt=1)

    def restart(self, kwargs):
        pump = kwargs["pump"]
        attempt = kwargs["attempt"]
        s = self.st[pump]
        if not s["pending"]:
            return  # mezitim zapnuto rucne nebo serie zrusena
        if self.get_state(pump) == "on":
            return
        if self.dry_run:
            self.log(f"{pump}: DRY RUN - zapnul bych pumpu (pokus {attempt})")
            self._reset(pump)
            return
        self.call_service("fan/turn_on", entity_id=pump)
        self.run_in(self.verify, self.verify_delay_s, pump=pump, attempt=attempt)

    def verify(self, kwargs):
        pump = kwargs["pump"]
        attempt = kwargs["attempt"]
        s = self.st[pump]
        if not s["pending"]:
            return  # zapnuti probehlo (on_change pending shodil)
        if attempt < 2:
            self.log(f"{pump}: po zapnuti stale '{self.get_state(pump)}', zkousim jeste jednou", level="WARNING")
            self.run_in(self.restart, 1, pump=pump, attempt=attempt + 1)
        else:
            self.log(f"{pump}: zapnuti se nepovedlo ani napodruhe, serie ukoncena", level="ERROR")
            self._reset(pump)

    def _reset(self, pump):
        self.st[pump] = {"on_since": None, "runs": 0, "pending": False}
