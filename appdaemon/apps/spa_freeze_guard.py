"""Protimrazova ochrana virivky (Balboa SPS21X2 + TC Pool Mini) - 2026-11-28.

Rezimy podle venkovni teploty (min z aktualni hodnoty a predpovedi):
  normal  (> thr_a)        : filtrace Balboa 10-16 + 16-22, nic dalsiho.
  mraz_A  (thr_b .. thr_a) : den 10-22 cirkulace; v noci kazdou hodinu 15min proplach (cyklus 1),
                             TC v noci vypnute (zadne kratke starty kompresoru),
                             cyklus 2 = pojistka (dead-man): okno 22,5 h, ktere HA kazdou hodinu
                             posouva pred sebou. Kdyz HA/WiFi/app vypadne, cirkulace nabehne sama.
  mraz_B  (<= thr_b)       : cirkulace nonstop (cyklus 1 10-16, cyklus 2 16-10), TC topi i v noci.

Vsechny casy se pocitaji v case panelu Balboa (spa cas = lokalni cas + spa_clock_offset_min).
Zapisy do Balboa: start a konec se zapisuji zvlast (HA time entity). Poradi:
  pojistka (cyklus 2) VZDY nejdriv konec (uz minuly cas), pak start -> aktualni cas nikdy neni v okne.
  Cyklus musi mit 15 min az 24 h; start == konec znamena 24 h (bezi hned).
Hlidani: Shelly faze A (cirkulace > circ_power_w), cidlo vymeniku TC, spirala (faze B), push notifikace.
dry_run: true = jen loguje, nic nezapisuje ani neovlada.
"""

import datetime as dt
import json
import os

import appdaemon.plugins.hass.hassapi as hass

N, A, B = "normal", "mraz_A", "mraz_B"
RANK = {N: 0, A: 1, B: 2}

C1S = "time.sps21x2_filter_cycle_1_start"
C1E = "time.sps21x2_filter_cycle_1_end"
C2S = "time.sps21x2_filter_cycle_2_start"
C2E = "time.sps21x2_filter_cycle_2_end"
C2EN = "switch.sps21x2_filter_cycle_2_enabled"
SPA = "climate.sps21x2"
TC = "climate.tc_virivka_klima"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".spa_freeze_guard_state.json")


def _hm(t):
    return t.strftime("%H:%M:00")


def _mins(hms):
    h, m = hms.split(":")[:2]
    return int(h) * 60 + int(m)


def _dur(start, end):
    """Delka cyklu v minutach podle pybalboa (start == end -> 24 h)."""
    d = (_mins(end) - _mins(start)) % 1440
    return 1440 if d == 0 else d


class SpaFreezeGuard(hass.Hass):

    def initialize(self):
        a = self.args
        self.dry = bool(a.get("dry_run", True))
        self.notify_dry = bool(a.get("notify_in_dry_run", False))
        self.notify_service = a.get("notify_service", "notify/mobile_app_iphone12")
        self.thr_a = float(a.get("threshold_flush", 2.0))
        self.thr_b = float(a.get("threshold_nonstop", -5.0))
        self.offset = int(a.get("spa_clock_offset_min", 0))
        self.flush_min = max(15, int(a.get("flush_minutes", 15)))
        self.night_start = int(a.get("night_start_hour", 22))   # spa cas, konec denni cirkulace
        self.day_start = int(a.get("day_start_hour", 10))       # spa cas, zacatek denni cirkulace
        self.gap_before = int(a.get("deadman_end_before_min", 5))
        self.gap_after = int(a.get("deadman_start_after_min", 85))
        self.exch_alarm = float(a.get("exchanger_alarm_temp", 8.0))
        self.no_circ_alarm_min = int(a.get("no_circulation_alarm_min", 100))
        self.tc_unavail_min = int(a.get("tc_unavailable_alarm_min", 20))
        self.circ_power = float(a.get("circ_power_w", 150))
        self.coil_current = float(a.get("coil_current_a", 5))
        self.balboa_night_target = a.get("balboa_night_target")  # None = cil Balboa nemenit
        self.e_out = a.get("outdoor_sensor", "sensor.venkovni_teplota")
        self.e_fc = a.get("forecast_sensor", "sensor.spa_predpoved_min_14h")
        self.e_circ = a.get("circ_power_sensor", "sensor.shellyem3_34945475ecce_channel_a_power")
        self.e_coil = a.get("coil_current_sensor", "sensor.shellyem3_34945475ecce_channel_b_current")
        self.cooldown = int(a.get("notify_cooldown_min", 60))

        st = self._load()
        self.mode = st.get("mode", N)
        self.tc_off_by_guard = bool(st.get("tc_off_by_guard", False))
        self.reason = "start"
        self.t_used = None
        self.last_circ = self.datetime()
        self.tc_last_ok = self.datetime()
        self.last_notify = {}
        self.queue = []
        self.last_write = "n/a"

        self.run_minutely(self.tick, dt.time(0, 0, 5))
        self.run_in(self.startup, 45)
        self.log("SpaFreezeGuard init: dry_run={} mode={} thr A/B={}/{} offset={}min".format(
            self.dry, self.mode, self.thr_a, self.thr_b, self.offset))

    # -- pomocne --------------------------------------------------------------

    def _load(self):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self):
        try:
            with open(STATE_FILE, "w") as f:
                json.dump({"mode": self.mode, "tc_off_by_guard": self.tc_off_by_guard}, f)
        except Exception as e:
            self.log("state save failed: {}".format(e), level="WARNING")

    def _num(self, entity, attribute=None):
        try:
            v = self.get_state(entity, attribute=attribute) if attribute else self.get_state(entity)
            return float(v)
        except (TypeError, ValueError):
            return None

    def spa_now(self):
        return self.datetime() + dt.timedelta(minutes=self.offset)

    def is_night(self, t):
        return t.hour >= self.night_start or t.hour < self.day_start

    def notify(self, key, msg, force=False):
        now = self.datetime()
        last = self.last_notify.get(key)
        if not force and last and (now - last).total_seconds() < self.cooldown * 60:
            return
        self.last_notify[key] = now
        self.log("NOTIFY [{}] {}".format(key, msg), level="WARNING")
        if self.dry and not self.notify_dry:
            return
        try:
            self.call_service(self.notify_service, title="Virivka - mrazova ochrana", message=msg)
        except Exception as e:
            self.log("notify failed: {}".format(e), level="ERROR")

    def publish(self):
        self.set_state("sensor.spa_guard_status", state=self.mode, attributes={
            "friendly_name": "Virivka mrazova ochrana",
            "icon": "mdi:snowflake-alert",
            "dry_run": self.dry,
            "reason": self.reason,
            "temp_used": self.t_used,
            "outdoor": self._num(self.e_out),
            "forecast_min": self._num(self.e_fc),
            "exchanger_temp": self._num(TC, "current_temperature"),
            "tc_off_by_guard": self.tc_off_by_guard,
            "last_write": self.last_write,
            "minutes_since_circulation": int((self.datetime() - self.last_circ).total_seconds() / 60),
            "updated": self.datetime().strftime("%Y-%m-%d %H:%M"),
        })

    # -- rozhodovani ----------------------------------------------------------

    def decide(self, allow_down):
        vals = [v for v in (self._num(self.e_out), self._num(self.e_fc)) if v is not None]
        if not vals:
            want, self.t_used, why = B, None, "venkovni teplota ani predpoved nejsou k dispozici"
        else:
            t = min(vals)
            self.t_used = t
            want = B if t <= self.thr_b else (A if t <= self.thr_a else N)
            why = "t={:.1f} (min z aktualni a predpovedi)".format(t)
        if RANK[want] < RANK[self.mode] and not allow_down:
            return
        if want != self.mode:
            self.log("MODE {} -> {} ({})".format(self.mode, want, why))
            self.notify("mode", "Rezim {} -> {} ({})".format(self.mode, want, why), force=True)
            self.mode = want
            self._save()
        self.reason = why

    def escalate(self, why):
        if self.mode != B:
            self.log("ESCALATE {} -> {}: {}".format(self.mode, B, why), level="WARNING")
            self.mode = B
            self.reason = why
            self._save()
            self.apply()

    # -- planovani cyklu ------------------------------------------------------

    def targets(self, now):
        """Vrati (c1_start, c1_end, c1_prefer, c2_start, c2_end, c2_prefer) v case panelu."""
        day = ("{:02d}:00:00".format(self.day_start), "{:02d}:00:00".format(self.night_start))
        if self.mode == N:
            return (day[0], "16:00:00", "end", "16:00:00", day[1], "end")
        if self.mode == B:
            return (day[0], "16:00:00", "end", "16:00:00", day[0], "end")
        # mraz_A
        nxt = now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
        if self.day_start <= nxt.hour <= self.night_start:
            c1 = (day[0], day[1], "start")
        else:
            c1 = (_hm(nxt), _hm(nxt + dt.timedelta(minutes=self.flush_min)), "start")
        c2e = _hm(now - dt.timedelta(minutes=self.gap_before))
        c2s = _hm(now + dt.timedelta(minutes=self.gap_after))
        return (c1[0], c1[1], c1[2], c2s, c2e, "end")

    def plan_cycle(self, e_start, e_end, new_s, new_e, prefer):
        cur_s, cur_e = self.get_state(e_start), self.get_state(e_end)
        if cur_s in (None, "unknown", "unavailable") or cur_e in (None, "unknown", "unavailable"):
            self.notify("balboa_unavailable", "Balboa neni dostupna, cykly nelze zapsat ({})".format(e_start))
            return []
        w_s = (e_start, new_s) if cur_s[:5] != new_s[:5] else None
        w_e = (e_end, new_e) if cur_e[:5] != new_e[:5] else None
        if not w_s or not w_e:
            return [w for w in (w_s, w_e) if w]
        # oba zapisy: zvol poradi tak, aby mezistav mel aspon 15 min
        ok_end_first = _dur(cur_s, new_e) >= 15
        ok_start_first = _dur(new_s, cur_e) >= 15
        if prefer == "end":
            return [w_e, w_s] if ok_end_first or not ok_start_first else [w_s, w_e]
        return [w_s, w_e] if ok_start_first or not ok_end_first else [w_e, w_s]

    def apply(self):
        now = self.spa_now()
        c1s, c1e, p1, c2s, c2e, p2 = self.targets(now)
        writes = []
        # pojistka jako prvni: je dulezitejsi nez proplach
        writes += self.plan_cycle(C2S, C2E, c2s, c2e, p2)
        writes += self.plan_cycle(C1S, C1E, c1s, c1e, p1)
        if self.get_state(C2EN) == "off":
            writes.insert(0, (C2EN, "on"))
        self.log("apply mode={} spa={} c1 {}-{} c2 {}-{} writes={}".format(
            self.mode, now.strftime("%H:%M"), c1s[:5], c1e[:5], c2s[:5], c2e[:5],
            ["{}={}".format(e.split("filter_")[-1], v[:5]) for e, v in writes]))
        self.queue = [{"entity": e, "value": v, "tries": 0} for e, v in writes]
        self.process_queue({})
        self.apply_tc(now)
        self.apply_balboa_target(now)
        self.publish()

    def process_queue(self, kwargs):
        if not self.queue:
            return
        item = self.queue[0]
        if self.dry:
            for it in self.queue:
                self.log("DRY would set {} = {}".format(it["entity"], it["value"]))
            self.queue = []
            self.last_write = "dry"
            return
        item["tries"] += 1
        try:
            if item["entity"].startswith("switch."):
                self.call_service("switch/turn_on", entity_id=item["entity"])
            else:
                self.call_service("time/set_value", entity_id=item["entity"], time=item["value"])
        except Exception as e:
            self.log("write {} failed: {}".format(item["entity"], e), level="ERROR")
        self.run_in(self.verify_write, 10)

    def verify_write(self, kwargs):
        if not self.queue:
            return
        item = self.queue[0]
        cur = self.get_state(item["entity"]) or ""
        ok = cur[:5] == item["value"][:5] if not item["entity"].startswith("switch.") else cur == "on"
        if ok:
            self.last_write = "ok {}".format(self.datetime().strftime("%H:%M"))
            self.queue.pop(0)
        elif item["tries"] >= 3:
            self.last_write = "FAILED {} {}".format(item["entity"], self.datetime().strftime("%H:%M"))
            self.notify("write_failed", "Zapis do Balboa selhal: {} = {} (je {}). Pojistka cyklem 2 zustava v platnosti.".format(
                item["entity"], item["value"][:5], cur))
            self.queue.pop(0)
        self.publish()
        if self.queue:
            self.run_in(self.process_queue, 2)

    # -- TC a cil Balboa ------------------------------------------------------

    def apply_tc(self, now):
        state = self.get_state(TC)
        if state in (None, "unknown", "unavailable"):
            return
        if self.mode == A and self.is_night(now):
            if state != "off":
                self.tc_set("off")
        elif self.tc_off_by_guard and state == "off":
            self.tc_set("heat")

    def tc_set(self, mode, tries=1):
        if self.dry:
            self.log("DRY would set TC hvac_mode = {}".format(mode))
            return
        self.log("TC hvac_mode -> {} (pokus {})".format(mode, tries))
        self.call_service("climate/set_hvac_mode", entity_id=TC, hvac_mode=mode)
        if mode == "off":
            self.tc_off_by_guard = True
            self._save()
        self.run_in(self.tc_verify, 20, mode=mode, tries=tries)

    def tc_verify(self, kwargs):
        mode, tries = kwargs["mode"], kwargs["tries"]
        if self.get_state(TC) == mode:
            if mode == "heat":
                self.tc_off_by_guard = False
                self._save()
            self.publish()
            return
        if tries < 3:
            self.tc_set(mode, tries + 1)
            return
        if mode == "off":
            self.notify("tc_off_failed", "TC virivky se nepodarilo vypnout na noc -> prechod na nonstop cirkulaci.")
            self.tc_off_by_guard = False
            self._save()
            self.escalate("TC nejde vypnout")
        else:
            self.notify("tc_on_failed", "TC virivky se nepodarilo zapnout! Vana chladne, zkontroluj TC.", force=True)

    def apply_balboa_target(self, now):
        if self.balboa_night_target is None or self.mode != A or not self.is_night(now):
            return
        tgt = self._num(SPA, "temperature")
        jets = [self.get_state("fan.sps21x2_pump_1"), self.get_state("fan.sps21x2_pump_2")]
        if tgt is None or tgt <= float(self.balboa_night_target) or "on" in jets:
            return
        if self.dry:
            self.log("DRY would set Balboa target {} -> {}".format(tgt, self.balboa_night_target))
            return
        self.call_service("climate/set_temperature", entity_id=SPA, temperature=float(self.balboa_night_target))

    # -- smycka ---------------------------------------------------------------

    def startup(self, kwargs):
        self.decide(allow_down=False)
        self.apply()

    def tick(self, kwargs):
        now = self.spa_now()
        self.watchdog(now)
        if now.minute == 50:
            # povolit zmirneni rezimu jen pred zacatkem dne a pred zacatkem noci
            allow_down = now.hour in ((self.day_start - 1) % 24, (self.night_start - 1) % 24)
            self.decide(allow_down)
            self.apply()
        elif self.mode == A and now.hour == (self.night_start - 1) % 24 and now.minute == 45:
            self.log("noc: vypinam TC 15 min pred koncem cirkulace")
            if self.get_state(TC) == "heat":
                self.tc_set("off")
        elif now.hour == self.day_start and now.minute == 3:
            if self.tc_off_by_guard:
                self.tc_set("heat")
        elif now.minute % 10 == 0:
            self.decide(allow_down=False)
            if self.mode != self.get_state("sensor.spa_guard_status"):
                self.apply()
            else:
                self.publish()

    def watchdog(self, now):
        real = self.datetime()
        p = self._num(self.e_circ)
        if p is not None and p > self.circ_power:
            self.last_circ = real
        tc_state = self.get_state(TC)
        tc_temp = self._num(TC, "current_temperature")
        if tc_state not in (None, "unknown", "unavailable") and tc_temp is not None:
            self.tc_last_ok = real
        if self.mode == N:
            return
        no_circ = (real - self.last_circ).total_seconds() / 60
        if no_circ > self.no_circ_alarm_min:
            self.notify("no_circ", "Virivka: cirkulace nebezela {:.0f} min v mrazu! Prechod na nonstop.".format(no_circ))
            self.escalate("bez cirkulace {:.0f} min".format(no_circ))
        if tc_temp is not None and tc_state not in ("unknown", "unavailable") and tc_temp < self.exch_alarm:
            self.notify("exch_cold", "Vymenik TC virivky ma {:.0f} C (venku {}). Prechod na nonstop cirkulaci.".format(
                tc_temp, self._num(self.e_out)))
            self.escalate("vymenik {:.0f} C".format(tc_temp))
        if self.mode == A and (real - self.tc_last_ok).total_seconds() / 60 > self.tc_unavail_min:
            self.notify("tc_unavail", "TC virivky je nedostupne > {} min, cidlo vymeniku nevidim. Prechod na nonstop.".format(
                self.tc_unavail_min))
            self.escalate("TC nedostupne")
        coil = self._num(self.e_coil)
        if self.mode == A and self.is_night(now) and coil is not None and coil > self.coil_current:
            self.notify("coil", "Virivka: v noci topi spirala ({:.1f} A), voda {} C, cil Balboa {} C.".format(
                coil, self._num(SPA, "current_temperature"), self._num(SPA, "temperature")))
