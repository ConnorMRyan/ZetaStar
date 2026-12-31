from __future__ import annotations

from sc2.bot_ai import BotAI
from sc2.ids.ability_id import AbilityId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2
from sc2.unit import Unit
from sc2.units import Units

from bot.common import (
    IGNORED_UNIT_TYPES,
    TOWNHALL_TYPES,
    install_safe_unit_order_patch,
)

install_safe_unit_order_patch()

from bot.army_director import ArmyDirector
from bot.economy_manager import EconomyManager
from bot.production_manager import ProductionManager
from bot.scout_manager import ScoutManager
from bot.strategy_manager import StrategyManager

IGNORED = IGNORED_UNIT_TYPES


class AlphaStarWannabe(BotAI):
    """Competitive Protoss Ladder AI decomposed into Economy, Scout, Strategy, Production, and Army managers."""

    def __init__(self):
        super().__init__()
        self.economy_manager = EconomyManager(self)
        self.scout_manager = ScoutManager(self)
        self.strategy_manager = StrategyManager(self)
        self.production_manager = ProductionManager(self)
        self.army_director = ArmyDirector(self)

        self.blink_announced = False
        self.prism_announced = False
        self.iteration: int = 0
        self.total_action_count: int = 0
        self.last_apm_report_iteration: int = 0
        self.last_60s_log_time: float = 0.0

        # Ladder Telemetry Metrics
        self.metric_workers_5min: int | None = None
        self.metric_unspent_7min: int | None = None
        self.metric_first_major_trade: dict | None = None
        self.metric_army_5min: str | None = None
        self.metric_army_10min: str | None = None
        self.metric_army_15min: str | None = None
        self.metric_first_attack_launch_time: float | None = None
        self.last_army_supply: int = 0
        self.last_trade_check_time: float = 0.0
        self.saving_for_nexus_stall_count: int = 0
        self.saving_for_nexus_total_stall_time: float = 0.0
        self.max_bases_taken: int = 1
        self.supply_blocked_seconds: float = 0.0
        self._last_step_time: float = 0.0

        # Debug chat cooldowns
        self.last_debug_chat_time: dict[str, float] = {}
        self.last_debug_strategy: str | None = None
        self.last_debug_defending: bool | None = None
        self.last_debug_attacking: bool | None = None

        # Mop-up / opponent concede stall detection
        self.mop_up_start_time: float | None = None
        self.mop_up_stall: bool = False
        self.opponent_functionally_defeated: bool = False

    async def debug_chat(self, category: str, message: str, team_only: bool = True):
        """Emits throttled debug chat to stdout and in-game chat."""
        cur = self.time
        last_t = self.last_debug_chat_time.get(category, -999.0)
        if cur - last_t >= 10.0:
            self.last_debug_chat_time[category] = cur
            log_msg = f"[{category}] {message}"
            print(f"[CHAT DEBUG @ {self.time_formatted}] {log_msg}")
            await self.chat_send(f"[{category}] {message}", team_only=team_only)

    async def report_debug_transitions(self):
        strategy = self.strategy_manager.timing_phase_name
        if strategy != self.last_debug_strategy:
            self.last_debug_strategy = strategy
            await self.debug_chat("STRATEGY", f"Build path: {strategy}")

        defending = self.army_director.base_defense_active
        if defending != self.last_debug_defending:
            previous_defending = self.last_debug_defending
            self.last_debug_defending = defending
            if defending:
                await self.debug_chat("DEFENSE", "Base defense engaged")
            elif previous_defending is not None:
                await self.debug_chat("DEFENSE", "Base defense cleared")

        attacking = self.army_director.attacking
        if attacking != self.last_debug_attacking:
            previous_attacking = self.last_debug_attacking
            self.last_debug_attacking = attacking
            if attacking:
                await self.debug_chat("ATTACK", "Army attack launched")
            elif previous_attacking is not None:
                await self.debug_chat("ATTACK", "Army attack ended")

    async def on_start(self):
        await self.chat_send("GL HF. Multi-manager neural combat matrix initialized.")

    def can_afford(self, item_id, check_supply_cost: bool = True) -> bool:
        """Reserve Nexus minerals for non-essential spending while saving."""
        exempt = {
            UnitTypeId.NEXUS,
            UnitTypeId.PROBE,
            UnitTypeId.PYLON,
            UnitTypeId.ASSIMILATOR,
            UnitTypeId.SHIELDBATTERY,
            AbilityId.BUILD_INTERCEPTORS,
        }
        if (
            self.economy_manager.saving_for_nexus
            and not self.economy_manager.has_urgent_military_need()
            and item_id not in exempt
        ):
            cost = self.calculate_cost(item_id)
            minerals = getattr(cost, "minerals", 0)
            if minerals and self.minerals - minerals < 400:
                return False
        return super().can_afford(item_id, check_supply_cost)

    def select_build_worker(self, pos: Unit | Point2, force: bool = False) -> Unit | None:
        scout_tag = self.scout_manager.scout_tag
        if scout_tag is None:
            return super().select_build_worker(pos, force)

        workers = self.workers.filter(lambda worker: worker.tag != scout_tag)
        if not workers:
            return None
        nearby_workers = workers.filter(lambda worker: (worker.is_gathering or worker.is_idle) and worker.distance_to(pos) < 20)
        if nearby_workers:
            workers = nearby_workers

        build_eligible_abilities = {
            AbilityId.MOVE,
            AbilityId.HARVEST_GATHER,
            AbilityId.HARVEST_RETURN,
        }
        for worker in workers.sorted_by_distance_to(pos).prefer_idle:
            if worker.tag not in self.unit_tags_received_action and (
                not worker.orders
                or (len(worker.orders) == 1 and worker.orders[0].ability.id in build_eligible_abilities)
            ):
                return worker
        return workers.random if force else None

    async def on_step(self, iteration: int):
        self.iteration = iteration
        if self._last_step_time > 0.0 and self.time > self._last_step_time:
            dt = self.time - self._last_step_time
            if self.supply_left <= 0 and self.supply_cap < 200:
                self.supply_blocked_seconds += dt
        self._last_step_time = self.time
        if self.townhalls.amount > self.max_bases_taken:
            self.max_bases_taken = self.townhalls.amount

        # 1. Step all decoupled managers in sequence
        await self.economy_manager.on_step(iteration)
        await self.scout_manager.on_step(iteration)
        await self.strategy_manager.on_step(iteration)
        await self.production_manager.on_step(iteration)
        await self.army_director.on_step(iteration)
        await self.report_debug_transitions()

        # 2. Mop-Up / Opponent Defeated Telemetry Detection (without forcing self-leave)
        visible_enemy_th = self.enemy_structures.filter(lambda s: s.type_id in TOWNHALL_TYPES)
        known_th = [
            t for t, _, _ in self.scout_manager.get_active_structures(ttl=180.0)
            if t in TOWNHALL_TYPES
        ]
        has_enemy_bases = bool(visible_enemy_th or known_th)
        has_enemy_threats = bool(self.threats() or self.scout_manager.get_active_units(ttl=60.0))

        if (
            self.time > 300.0
            and self.scout_manager.enemy_base_seen
            and self.scout_manager.enemy_base_search_complete
            and not has_enemy_bases
            and not has_enemy_threats
        ):
            if self.mop_up_start_time is None:
                self.mop_up_start_time = self.time
            elif self.time - self.mop_up_start_time >= 60.0:
                self.mop_up_stall = True
                self.opponent_functionally_defeated = True
                await self.debug_chat("MOP_UP", f"Opponent functionally defeated @ {self.time_formatted}. Sweeping remaining structures.")
        else:
            self.mop_up_start_time = None

        # 3. 60-Second Game Status Logging
        self.log_game_status_60s()

        # 4. Ladder Telemetry Logging
        self.record_telemetry()

        # 5. Flavour Chat & Status Announcements
        if not self.blink_announced and UpgradeId.BLINKTECH in self.state.upgrades:
            self.blink_announced = True
            await self.chat_send("Blink online. Targeting vectors updated.")

        if not self.prism_announced and self.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING}):
            self.prism_announced = True
            await self.chat_send("Warp Prism deployed. Forward phasing operational.")

        # 6. Real-time APM Tracking
        self.total_action_count += len(self.actions)

    def log_game_status_60s(self):
        if self.time - self.last_60s_log_time >= 60.0:
            self.last_60s_log_time = self.time

            # 1. Base count & workers
            base_count = self.townhalls.amount
            ready_bases = self.townhalls.ready.amount
            workers = self.supply_workers
            max_workers = getattr(self.strategy_manager, "worker_cap", 70)

            # 2. Army composition
            army_types = {}
            for u in self.units:
                if u.type_id not in {UnitTypeId.PROBE, UnitTypeId.LARVA, UnitTypeId.EGG}:
                    army_types[u.type_id.name] = army_types.get(u.type_id.name, 0) + 1
            army_comp_str = ", ".join(f"{count} {name}" for name, count in sorted(army_types.items())) or "No army"

            # Keep expired sightings visible as history, never as current tactical intel.
            known_enemy_str = self.scout_manager.get_enemy_composition_status()

            # 4. Current tactical plan & scout opening directive
            timing_directive = self.strategy_manager.timing_phase_name
            combat_units = self.army_director.get_combat_units()
            squad_size = len(self.army_director.attack_squad_tags)
            total_combat = len(combat_units)
            defense_threats_count = len(self.army_director.get_defense_threats())
            rally_pos = self.army_director.get_rally_point()
            near_rally_count = len(combat_units.closer_than(16, rally_pos)) if combat_units else 0
            rally_ratio = (near_rally_count / max(1, total_combat))

            if self.army_director.attacking:
                current_plan = f"Attacking (Squad size: {squad_size}/{total_combat} @ target)"
            elif defense_threats_count > 0:
                current_plan = f"Defending Bases ({defense_threats_count} active base threats)"
            elif ready_bases < 3 and self.time > 300:
                current_plan = "Macro Expansion (Taking 3rd base & tech scaling)"
            else:
                current_plan = f"Rally & Regroup ({rally_ratio * 100:.0f}% grouped at choke, supply: {self.supply_army}/{self.strategy_manager.timing_attack_supply})"

            launch_diag = (
                f"Attacking: {self.army_director.attacking} | Squad: {squad_size}/{total_combat} | "
                f"Defense Threats: {defense_threats_count} | Rally Grouping: {rally_ratio * 100:.0f}% | "
                f"Attack Supply Target: {self.strategy_manager.timing_attack_supply}"
            )

            print("\n" + "=" * 70)
            print(f"[STATUS REPORT @ {self.time_formatted}] (Game Time: {int(self.time)}s)")
            print(f"  • Strategy Directive: {timing_directive}")
            print(f"  • Bases: {ready_bases} ready ({base_count} total) | Workers: {workers}/{max_workers}")
            print(f"  • Army Composition: {army_comp_str} (Supply: {self.supply_army})")
            print(f"  • Known Enemy Composition: {known_enemy_str}")
            print(f"  • Current Plan: {current_plan}")
            print(f"  • Launch Diagnostics: {launch_diag}")
            apm = (self.total_action_count / self.time) * 60 if self.time > 0 else 0.0
            print(
                f"  • Bank: Minerals {self.minerals} | Gas {self.vespene} | Upgrades: {len(self.state.upgrades)} | "
                f"Supply Blocked: {self.supply_blocked_seconds:.1f}s | APM: {apm:.0f}"
            )
            print("=" * 70 + "\n")

    def record_telemetry(self):
        # Track first attack launch time
        if self.metric_first_attack_launch_time is None and self.army_director.attacking:
            self.metric_first_attack_launch_time = round(self.time, 1)
            print(f"[TELEMETRY] First Attack Launched @ {self.time_formatted} ({self.metric_first_attack_launch_time}s)")

        # Helper to get army breakdown string
        def get_army_summary():
            army_types = {}
            for u in self.units:
                if u.type_id not in {UnitTypeId.PROBE, UnitTypeId.LARVA, UnitTypeId.EGG}:
                    army_types[u.type_id.name] = army_types.get(u.type_id.name, 0) + 1
            return ", ".join(f"{c} {n}" for n, c in sorted(army_types.items())) or "No army"

        # Metric 1: Workers & Army at 5:00 (300s)
        if self.metric_workers_5min is None and self.time >= 300:
            self.metric_workers_5min = self.supply_workers
            self.metric_army_5min = get_army_summary()
            print(f"[TELEMETRY] 5:00 Probe Count: {self.metric_workers_5min} | Army: {self.metric_army_5min}")

        # Metric 2: Unspent Resources at 7:00 (420s)
        if self.metric_unspent_7min is None and self.time >= 420:
            self.metric_unspent_7min = self.minerals + self.vespene
            print(f"[TELEMETRY] 7:00 Unspent Resources: {self.metric_unspent_7min} (M: {self.minerals}, G: {self.vespene})")

        # Metric 3: Army at 10:00 (600s)
        if self.metric_army_10min is None and self.time >= 600:
            self.metric_army_10min = get_army_summary()
            print(f"[TELEMETRY] 10:00 Army Composition: {self.metric_army_10min}")

        # Metric 4: Army at 15:00 (900s)
        if self.metric_army_15min is None and self.time >= 900:
            self.metric_army_15min = get_army_summary()
            print(f"[TELEMETRY] 15:00 Army Composition: {self.metric_army_15min}")

        # Metric 5: First Major Army Trade (loss of >= 8 army supply within a small interval)
        if self.metric_first_major_trade is None and self.time > 180:
            if self.last_army_supply > 0:
                supply_loss = self.last_army_supply - self.supply_army
                if supply_loss >= 8:
                    self.metric_first_major_trade = {
                        "time": self.time_formatted,
                        "supply_lost": supply_loss,
                        "remaining_army": self.supply_army,
                        "minerals_bank": self.minerals,
                        "gas_bank": self.vespene,
                    }
                    print(f"[TELEMETRY] First Major Army Trade @ {self.time_formatted}: Lost {supply_loss} supply (Remaining: {self.supply_army})")
            if self.time - self.last_trade_check_time >= 3.0:
                self.last_army_supply = self.supply_army
                self.last_trade_check_time = self.time

    # ---------------- Shared Geometric / Unit Helpers ----------------

    def threats(self) -> Units:
        return self.enemy_units.filter(lambda e: e.type_id not in IGNORED and (not e.is_cloaked or e.is_revealed))

    def retreat_point(self, unit: Unit, threats: Units, step: float = 6) -> Point2:
        if not threats:
            return self.start_location
        center = threats.center
        away = unit.position.towards(center, -step)
        if self.in_pathing_grid(away):
            return away
        # Fall back toward main base
        return unit.position.towards(self.start_location, step)
