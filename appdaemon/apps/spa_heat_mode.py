"""Rezim koupele virivky ("Ohrej virivku") - 2026-12-05.

Ovlada se pres input_boolean.virivka_ohrev (tlacitko na tabletu).

  ZAPNUTO : Balboa cil = heat_target (38), TC cil = tc_heat_target (38).
            Kdyz cidlo Balboa dosahne heat_target: push notifikace + TC cil = tc_hold_target (36).
  VYPNUTO : Balboa cil = idle_balboa (31), TC cil = idle_tc (35).

Automaticke vypnuti rezimu:
  - po koupeli: trysky bezely aspon min_jet_run_s (minutove proplachy filtrace se nepocitaji)
    a pak jsou vsechny jet pumpy jets_off_min minut vypnute;
  - pojistka: no_bath_timeout_min po nahrati, pokud mezitim trysky nebezely.

TC cil se nastavuje pres input_number.tc_virivka_teplota_cil (pool_tc_poller ho propise do TC),
takze helper a zarizeni zustavaji shodne.
"""

import appdaemon.plugins.hass.hassapi as hass

SPA = "climate.sps21x2"


class SpaHeatMode(hass.Hass):

    def initialize(self):
        a = self.args
        self.switch = a.get("switch", "input_boolean.virivka_ohrev")
        self.tc_helper = a.get("tc_helper", "input_number.tc_virivka_teplota_cil")
        self.pumps = a.get("pumps", ["fan.sps21x2_pump_1", "fan.sps21x2_pump_2"])
        self.notify_service = a.get("notify_service", "notify/mobile_app_iphone12")
        self.heat_target = float(a.get("heat_target", 38))
        self.tc_heat_target = float(a.get("tc_heat_target", 38))
        self.tc_hold_target = float(a.get("tc_hold_target", 36))
        self.idle_balboa = float(a.get("idle_balboa", 31))
        self.idle_tc = float(a.get("idle_tc", 35))
        self.jets_off_s = float(a.get("jets_off_min", 30)) * 60
        self.no_bath_s = float(a.get("no_bath_timeout_min", 60)) * 60
        self.min_jet_run_s = float(a.get("min_jet_run_s", 180))
        self.dry_run = bool(a.get("dry_run", False))

        self.reached = False      # voda uz dosahla heat_target
        self.bathed = False       # trysky uz bezely dost dlouho -> probehla koupel
        self.h_safety = None      # pojistka bez koupele
        self.h_jets_off = None    # 30 min po vypnuti trysek
        self.h_jet_run = {}       # pumpa -> timer "bezi dost dlouho"

        self.listen_state(self.on_switch, self.switch)
        self.listen_state(self.on_temp, SPA, attribute="current_temperature")
        for p in self.pumps:
            self.listen_state(self.on_pump, p)

        state = self.get_state(self.switch)
        self.log(f"SpaHeatMode: {self.switch}={state}, ohrev {self.heat_target}/{self.tc_heat_target} "
                 f"(drzeni TC {self.tc_hold_target}), klid {self.idle_balboa}/{self.idle_tc}, "
                 f"trysky off {self.jets_off_s / 60:.0f} min, pojistka {self.no_bath_s / 60:.0f} min, dry_run={self.dry_run}")

        # navazani po restartu appky: cile neprepisujeme, jen obnovime hlidani
        if state == "on":
            t = self._water()
            if self._jets_on():
                self.bathed = True  # trysky bezi -> bereme jako probihajici koupel
            if t is not None and t >= self.heat_target:
                self.reached = True
                if not self.bathed:
                    self._start_safety()
                self.log(f"Po startu: rezim zapnuty, voda {t} C uz je na cili (bez nove notifikace)")
            else:
                self.log(f"Po startu: rezim zapnuty, voda {t} C, cekam na {self.heat_target} C")

    # ---------- pomocne ----------
    def _water(self):
        try:
            return float(self.get_state(SPA, attribute="current_temperature"))
        except (TypeError, ValueError):
            return None

    def _jets_on(self):
        return any(self.get_state(p) == "on" for p in self.pumps)

    def _cancel(self, name):
        h = getattr(self, name)
        if h is not None:
            try:
                self.cancel_timer(h)
            except Exception:  # noqa: BLE001
                pass
            setattr(self, name, None)

    def _notify(self, msg):
        self.log(f"NOTIFY: {msg}")
        if self.dry_run:
            return
        try:
            self.call_service(self.notify_service, title="Vířivka", message=msg)
        except Exception as e:  # noqa: BLE001
            self.log(f"notifikace selhala: {e}", level="WARNING")

    def _set_balboa(self, temp):
        self.log(f"Balboa cil -> {temp}")
        if not self.dry_run:
            self.call_service("climate/set_temperature", entity_id=SPA, temperature=temp)
            self.run_in(self._verify_balboa, 30, temp=temp, attempt=1)

    def _verify_balboa(self, kwargs):
        want = kwargs["temp"]
        # mezitim se rezim mohl prepnout -> overuj jen pokud je to stale aktualni pozadavek
        expected = self.heat_target if self.get_state(self.switch) == "on" else self.idle_balboa
        if want != expected:
            return
        try:
            have = float(self.get_state(SPA, attribute="temperature"))
        except (TypeError, ValueError):
            have = None
        if have == want:
            return
        if kwargs["attempt"] < 3:
            self.log(f"Balboa cil je {have}, chci {want} -> opakuji (pokus {kwargs['attempt'] + 1})", level="WARNING")
            self.call_service("climate/set_temperature", entity_id=SPA, temperature=want)
            self.run_in(self._verify_balboa, 30, temp=want, attempt=kwargs["attempt"] + 1)
        else:
            self.log(f"Balboa cil se nepodarilo nastavit na {want} (je {have})", level="ERROR")
            self._notify(f"Nepodařilo se nastavit cíl Balboa na {want:g} °C (je {have}).")

    def _set_tc(self, temp):
        self.log(f"TC cil -> {temp}")
        if not self.dry_run:
            self.call_service("input_number/set_value", entity_id=self.tc_helper, value=temp)

    # ---------- prepinac ----------
    def on_switch(self, entity, attribute, old, new, kwargs):
        if new == old or new not in ("on", "off"):
            return
        if old not in ("on", "off"):
            return  # navrat z unavailable/unknown (restart HA) neni zmacknuti tlacitka
        self._cancel("h_safety")
        self._cancel("h_jets_off")
        self.reached = False
        self.bathed = False

        if new == "on":
            self.log("Rezim koupele ZAPNUT")
            self._set_balboa(self.heat_target)
            self._set_tc(self.tc_heat_target)
            if self._jets_on():
                self.bathed = True
            t = self._water()
            if t is not None and t >= self.heat_target:
                self._on_reached(t)
        else:
            self.log("Rezim koupele VYPNUT -> klidove hodnoty")
            self._set_balboa(self.idle_balboa)
            self._set_tc(self.idle_tc)

    # ---------- teplota ----------
    def on_temp(self, entity, attribute, old, new, kwargs):
        if self.reached or self.get_state(self.switch) != "on":
            return
        try:
            t = float(new)
        except (TypeError, ValueError):
            return
        if t >= self.heat_target:
            self._on_reached(t)

    def _on_reached(self, t):
        self.reached = True
        self.log(f"Voda {t} C >= {self.heat_target} C -> nahrato")
        self._notify(f"Vířivka je nahřátá na {t:g} °C.")
        self._set_tc(self.tc_hold_target)
        if not self.bathed and not self._jets_on():
            self._start_safety()

    def _start_safety(self):
        self._cancel("h_safety")
        self.h_safety = self.run_in(self._safety_fire, self.no_bath_s)

    def _safety_fire(self, kwargs):
        self.h_safety = None
        if self.get_state(self.switch) != "on" or self.bathed or self._jets_on():
            return
        self.log("Pojistka: po nahrati se nikdo nekoupal -> vypinam rezim")
        self._notify(f"Vířivka: {self.no_bath_s / 60:.0f} min po nahřátí bez koupele, vracím klidový režim.")
        self._switch_off()

    # ---------- trysky ----------
    def on_pump(self, entity, attribute, old, new, kwargs):
        if new == old or self.get_state(self.switch) != "on":
            return
        if new == "on":
            self._cancel("h_jets_off")
            if not self.bathed and entity not in self.h_jet_run:
                self.h_jet_run[entity] = self.run_in(self._jet_ran, self.min_jet_run_s, pump=entity)
            return
        # pumpa se vypnula (nebo je nedostupna)
        h = self.h_jet_run.pop(entity, None)
        if h is not None:
            try:
                self.cancel_timer(h)
            except Exception:  # noqa: BLE001
                pass
        if self._jets_on():
            return
        if self.bathed:
            if self.h_jets_off is None:
                self.h_jets_off = self.run_in(self._jets_off_fire, self.jets_off_s)
                self.log(f"Trysky vypnute, za {self.jets_off_s / 60:.0f} min vratim klidovy rezim (pokud se nezapnou)")
        elif self.reached and self.h_safety is None:
            # kratky beh trysek (ne koupel) po nahrati -> pojistka musi bezet dal
            self._start_safety()

    def _jet_ran(self, kwargs):
        pump = kwargs["pump"]
        self.h_jet_run.pop(pump, None)
        if self.get_state(self.switch) != "on" or self.get_state(pump) != "on":
            return
        if not self.bathed:
            self.bathed = True
            self._cancel("h_safety")
            self.log(f"{pump} bezi {self.min_jet_run_s / 60:.0f} min -> koupel probiha, pojistka zrusena")

    def _jets_off_fire(self, kwargs):
        self.h_jets_off = None
        if self.get_state(self.switch) != "on" or self._jets_on():
            return
        self.log(f"Trysky {self.jets_off_s / 60:.0f} min vypnute po koupeli -> vypinam rezim")
        self._switch_off()

    def _switch_off(self):
        if self.dry_run:
            self.log("DRY RUN - vypnul bych rezim")
            return
        self.call_service("input_boolean/turn_off", entity_id=self.switch)
