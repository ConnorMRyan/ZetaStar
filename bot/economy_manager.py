from __future__ import annotations

from typing import TYPE_CHECKING
from sc2.ids.unit_typeid import UnitTypeId
from sc2.position import Point2

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe


class EconomyManager:
    """Manages worker production, saturation, gas capping, dynamic capacity, transfers, and continuous expansion timing."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot
        self.hard_worker_cap = 70
        self.last_60s_log_time = 0.0
        self.saving_for_nexus = False
        self.saving_for_nexus_start_time = 0.0
        self.nexus_saving_stall_debt = 0.0
        self.nexus_military_relief_until = 0.0
        self.gas_capping_active = False

    def reset_nexus_saving(self):
        self.saving_for_nexus = False
        self.saving_for_nexus_start_time = 0.0

    def has_urgent_military_need(self) -> bool:
        army_director = getattr(self.bot, "army_director", None)
        if army_director is not None and army_director.get_defense_threats():
            return True
        return getattr(self.bot, "time", 0.0) < self.nexus_military_relief_until

    def record_nexus_saving_stall(self, duration: float):
        self.bot.saving_for_nexus_stall_count += 1
        self.bot.saving_for_nexus_total_stall_time += duration
        self.nexus_saving_stall_debt += duration
        if self.nexus_saving_stall_debt >= 50.0:
            self.nexus_military_relief_until = max(
                self.nexus_military_relief_until,
                self.bot.time + 60.0,
            )
            self.nexus_saving_stall_debt = 0.0

    async def on_step(self, iteration: int):
        self.build_workers()
        await self.manage_gas_and_assimilators()
        await self.expand()
        await self.manage_worker_distribution(iteration)
        self.log_bases_status_60s()

    def get_active_townhalls(self) -> list:
        """A base counts as active only if it still has mineral patches nearby."""
        active = []
        for th in self.bot.townhalls.ready:
            minerals = self.bot.mineral_field.closer_than(10, th)
            if minerals:
                active.append(th)
        return active

    def calculate_ideal_worker_capacity(self) -> int:
        """Real worker capacity: sum of ideal_harvesters of active Nexuses plus ready Assimilators with gas."""
        active_nexuses = self.get_active_townhalls()
        capacity = 0
        for nexus in active_nexuses:
            capacity += nexus.ideal_harvesters

        # Add ready assimilators that still have vespene gas
        for gas_building in self.bot.gas_buildings.ready:
            if gas_building.vespene_contents > 0:
                capacity += gas_building.ideal_harvesters

        # Oversaturation is allowed only while a Nexus is under construction: build up to 8 extra workers
        pending_nexuses = self.bot.already_pending(UnitTypeId.NEXUS)  # includes unfinished ones
        if pending_nexuses > 0:
            capacity += 8 * pending_nexuses

        dynamic_worker_cap = getattr(self.bot.strategy_manager, "worker_cap", self.hard_worker_cap)
        if not isinstance(dynamic_worker_cap, int):
            dynamic_worker_cap = self.hard_worker_cap
        return min(dynamic_worker_cap, capacity)

    def build_workers(self):
        active_townhalls = self.get_active_townhalls()
        if not active_townhalls:
            return

        target_workers = self.calculate_ideal_worker_capacity()
        pending_probes = self.bot.already_pending(UnitTypeId.PROBE)

        for nexus in active_townhalls:
            if nexus.is_idle:
                if self.bot.supply_workers + pending_probes < target_workers:
                    if self.bot.can_afford(UnitTypeId.PROBE):
                        nexus.train(UnitTypeId.PROBE)
                        pending_probes += 1

    async def manage_gas_and_assimilators(self):
        # Build assimilators at active townhalls
        if not self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready and not self.bot.structures(UnitTypeId.GATEWAY).ready:
            return

        active_nexuses = self.get_active_townhalls()
        if not active_nexuses:
            return

        active_bases = len(active_nexuses)
        active_gas_buildings = sum(
            1
            for assimilator in self.bot.gas_buildings.ready
            if assimilator.vespene_contents > 0
            and any(assimilator.distance_to(nexus) < 10 for nexus in active_nexuses)
        )
        total_assimilators = active_gas_buildings + self.bot.already_pending(UnitTypeId.ASSIMILATOR)

        # Scale gas with active base count: up to 2 per active base
        desired_gas = min(active_bases * 2, 8)

        for nexus in active_nexuses:
            if total_assimilators >= desired_gas:
                break
            geysers = self.bot.vespene_geyser.closer_than(10, nexus)
            for geyser in geysers:
                if total_assimilators >= desired_gas:
                    break
                if not self.bot.gas_buildings.closer_than(2, geyser):
                    if self.bot.can_afford(UnitTypeId.ASSIMILATOR):
                        if await self.bot.build(UnitTypeId.ASSIMILATOR, geyser):
                            total_assimilators += 1
                        break

        # Smart Gas Capping: Prevent floating large gas while starved for minerals
        self.gas_capping_active = self.bot.vespene > 800 and self.bot.minerals < 250
        mineral_fields = self.bot.mineral_field
        if self.gas_capping_active and mineral_fields:
            for assimilator in self.bot.gas_buildings.ready:
                excess = assimilator.assigned_harvesters - 1
                if excess <= 0:
                    continue
                probes = [
                    probe
                    for probe in self.bot.workers
                    if any(getattr(order, "target", None) == assimilator.tag for order in probe.orders)
                ]
                probes.sort(key=lambda probe: probe.distance_to(assimilator))
                target_mineral = mineral_fields.closest_to(assimilator)
                for probe in probes[:excess]:
                    probe.gather(target_mineral)

    async def expand(self):
        # already_pending covers build orders and unfinished Nexuses
        pending_nexus_count = self.bot.already_pending(UnitTypeId.NEXUS)
        if pending_nexus_count > 0:
            self.reset_nexus_saving()
            return

        # Do not expand while our base is under direct local attack
        threats = self.bot.threats()
        if any(threats.closer_than(20, th.position) for th in self.bot.townhalls):
            self.reset_nexus_saving()
            return

        active_bases = self.get_active_townhalls()
        active_count = len(active_bases)
        game_time = self.bot.time
        strat = self.bot.strategy_manager

        # If scout detected rush/aggression, delay 3rd base until defense is established
        if active_count >= 2 and strat.delay_third_base and game_time < 390.0 and self.bot.supply_army < 55:
            self.reset_nexus_saving()
            return

        # Expansion criteria:
        # Base 2 (Natural): at ~19 workers or 400 minerals
        # Base 3+: when army is established and active bases are nearly saturated (assigned >= ideal - 2)
        #          or any active base has < 4 mineral patches remaining.
        should_expand = False

        if active_count == 0:
            should_expand = True  # rebuild after losing or mining out every base
        elif active_count == 1:
            if self.bot.supply_workers >= 19 or self.bot.minerals >= 400:
                should_expand = True
        elif active_count >= 2:
            # Check saturation of current active bases
            nearly_saturated = all(
                th.assigned_harvesters >= th.ideal_harvesters - 2
                for th in active_bases
            )
            # Check if any active base is close to mining out
            close_to_mining_out = any(
                len(self.bot.mineral_field.closer_than(10, th)) < 4
                for th in active_bases
            )
            minimum_army_supply = max(24, active_count * 18)
            army_established = self.bot.supply_army >= minimum_army_supply

            if army_established and (nearly_saturated or close_to_mining_out):
                should_expand = True

        if not should_expand:
            self.reset_nexus_saving()
            return

        candidates = [
            location
            for location in self.bot.expansion_locations_list
            if not self.bot.townhalls.closer_than(10, location)
            and not self.bot.enemy_units.closer_than(15, location)
            and not self.bot.enemy_structures.closer_than(15, location)
        ]
        bases_to_measure_from = active_bases or [self.bot.start_location]
        location = min(
            candidates,
            key=lambda point: min(base.distance_to(point) for base in bases_to_measure_from),
            default=None,
        )
        if not location:
            self.reset_nexus_saving()
            return
        # Check for threats at the expansion location, not only at the start location
        if self.bot.can_afford(UnitTypeId.NEXUS):
            built = await self.bot.build(UnitTypeId.NEXUS, location, max_distance=5)
            if built:
                self.nexus_saving_stall_debt = 0.0
            self.reset_nexus_saving()
        else:
            if self.has_urgent_military_need():
                self.reset_nexus_saving()
                return
            if not self.saving_for_nexus:
                self.saving_for_nexus = True
                self.saving_for_nexus_start_time = game_time
            elif game_time - self.saving_for_nexus_start_time > 25.0:
                # Escape hatch: don't stay locked if minerals stall for > 25 seconds
                stall_duration = game_time - self.saving_for_nexus_start_time
                self.record_nexus_saving_stall(stall_duration)
                self.reset_nexus_saving()

    async def manage_worker_distribution(self, iteration: int):
        # 1. Transfer idle or gathering probes from mined-out bases
        active_nexuses = self.get_active_townhalls()
        active_tags = {n.tag for n in active_nexuses}
        if active_nexuses:
            for nexus in self.bot.townhalls.ready:
                if nexus.tag not in active_tags:
                    stranded_probes = [
                        probe
                        for probe in self.bot.workers.closer_than(10, nexus)
                        if probe.is_gathering or probe.is_idle
                    ]
                    for probe in stranded_probes:
                        target_nexus = min(active_nexuses, key=lambda n: n.assigned_harvesters - n.ideal_harvesters)
                        target_mineral = self.bot.mineral_field.closer_than(10, target_nexus)
                        if target_mineral:
                            probe.gather(target_mineral.closest_to(target_nexus))

        if iteration % 8 == 0:
            if self.gas_capping_active:
                # Rebalance minerals only so distribute_workers() does not refill capped assimilators
                mineral_fields = self.bot.mineral_field
                if active_nexuses and mineral_fields:
                    for probe in self.bot.workers.idle:
                        target_nexus = min(active_nexuses, key=lambda n: n.assigned_harvesters - n.ideal_harvesters)
                        target_mineral = mineral_fields.closer_than(10, target_nexus)
                        if target_mineral:
                            probe.gather(target_mineral.closest_to(target_nexus))
            else:
                await self.bot.distribute_workers()

    def log_bases_status_60s(self):
        """Log for each base every 60 seconds: assigned / ideal workers and minerals remaining."""
        if self.bot.time - self.last_60s_log_time >= 60.0:
            self.last_60s_log_time = self.bot.time
            print(f"\n[BASE STATUS REPORT @ {self.bot.time_formatted}]")
            for idx, th in enumerate(self.bot.townhalls.ready, 1):
                minerals_near = self.bot.mineral_field.closer_than(10, th)
                total_minerals_remaining = sum(m.mineral_contents for m in minerals_near)
                is_active = len(minerals_near) > 0
                active_str = "Active" if is_active else "Mined Out"
                print(
                    f"  Base {idx} ({active_str}): Harvesters {th.assigned_harvesters}/{th.ideal_harvesters} | "
                    f"Mineral Patches: {len(minerals_near)} ({total_minerals_remaining} mins left)"
                )
            print("-" * 50)
