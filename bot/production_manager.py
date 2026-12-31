from __future__ import annotations

from math import ceil, cos, pi, sin
from typing import TYPE_CHECKING
from sc2.data import Race
from sc2.ids.ability_id import AbilityId
from sc2.ids.buff_id import BuffId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.position import Point2

if TYPE_CHECKING:
    from bot.alphastar_wannabe import AlphaStarWannabe


class ProductionManager:
    """Manages tech tree progression, building construction, upgrades, warp-ins, and Chrono Boost."""

    def __init__(self, bot: AlphaStarWannabe):
        self.bot = bot
        self.max_gates = 8
        self.max_robos = 2
        self.last_battery_build_time = -999.0
        self.last_battery_recharge_time = -999.0

    def get_air_resource_reserve(self) -> tuple[int, int]:
        strat = self.bot.strategy_manager
        ready_bases = len(self.bot.townhalls.ready)
        if self.bot.supply_army < max(24, ready_bases * 12):
            return 0, 0

        targets = (
            (UnitTypeId.TEMPEST, strat.target_tempests),
            (UnitTypeId.CARRIER, strat.target_carriers),
            (UnitTypeId.VOIDRAY, strat.target_voidrays),
        )
        unmet_targets = {
            unit_type: target - len(self.bot.units(unit_type)) - self.bot.already_pending(unit_type)
            for unit_type, target in targets
        }
        if not any(count > 0 for count in unmet_targets.values()):
            return 0, 0

        stargates = self.bot.structures(UnitTypeId.STARGATE)
        if not stargates and not self.bot.already_pending(UnitTypeId.STARGATE) and ready_bases >= 2:
            reserve_for = UnitTypeId.STARGATE
        elif not stargates.ready:
            return 0, 0
        elif (
            (unmet_targets[UnitTypeId.TEMPEST] > 0 or unmet_targets[UnitTypeId.CARRIER] > 0)
            and not self.bot.structures(UnitTypeId.FLEETBEACON)
            and not self.bot.already_pending(UnitTypeId.FLEETBEACON)
        ):
            reserve_for = UnitTypeId.FLEETBEACON
        else:
            idle_powered_stargates = [sg for sg in stargates.ready.idle if sg.is_powered]
            if not idle_powered_stargates:
                return 0, 0
            if unmet_targets[UnitTypeId.TEMPEST] > 0 and self.bot.structures(UnitTypeId.FLEETBEACON).ready:
                reserve_for = UnitTypeId.TEMPEST
            elif unmet_targets[UnitTypeId.CARRIER] > 0 and self.bot.structures(UnitTypeId.FLEETBEACON).ready:
                reserve_for = UnitTypeId.CARRIER
            elif unmet_targets[UnitTypeId.VOIDRAY] > 0:
                reserve_for = UnitTypeId.VOIDRAY
            else:
                return 0, 0

        cost = self.bot.calculate_cost(reserve_for)
        return int(cost.minerals), int(cost.vespene)

    def can_afford_preserving_air(self, item_id: UnitTypeId | UpgradeId) -> bool:
        if not self.bot.can_afford(item_id):
            return False
        if item_id in {UnitTypeId.TEMPEST, UnitTypeId.CARRIER, UnitTypeId.VOIDRAY}:
            return True

        reserve_minerals, reserve_vespene = self.get_air_resource_reserve()
        if not reserve_minerals and not reserve_vespene:
            return True

        cost = self.bot.calculate_cost(item_id)
        return (
            self.bot.minerals - cost.minerals >= reserve_minerals
            and self.bot.vespene - cost.vespene >= reserve_vespene
        )

    async def on_step(self, iteration: int):
        chrono_nexus_tags = self.handle_chrono_boost()
        await self.handle_battery_overcharge(chrono_nexus_tags)
        await self.build_pylons()
        await self.research_upgrades()
        await self.train_and_warp_army()
        await self.build_tech_and_production()

    def _pick_stable_base(self):
        ready_bases = list(self.bot.townhalls.ready)
        if not ready_bases:
            return None
        return min(ready_bases, key=lambda th: (th.distance_to(self.bot.start_location), th.tag))

    def _pick_stable_pylon(self, pylons):
        pylon_list = list(pylons)
        if not pylon_list:
            return pylons.closest_to(self.bot.start_location)
        return min(pylon_list, key=lambda pylon: (pylon.distance_to(self.bot.start_location), pylon.tag))

    @staticmethod
    def _warp_candidate_position(target_pos: Point2, slot_index: int) -> Point2:
        radius = 2.0 + (slot_index // 6) * 1.2
        angle = (slot_index % 6) * (pi / 3.0)
        return Point2((target_pos.x + cos(angle) * radius, target_pos.y + sin(angle) * radius))

    def handle_chrono_boost(self):
        boosted: set[int] = set()
        used_nexus_tags: set[int] = set()
        active_townhalls = [
            th
            for th in self.bot.townhalls.ready
            if self.bot.mineral_field.closer_than(10, th)
        ]
        army_director = getattr(self.bot, "army_director", None)
        severe_base_defense = bool(
            army_director
            and getattr(army_director, "base_defense_active", False)
            and getattr(army_director, "defense_threat_is_severe", False)
        )
        defense_focus = getattr(army_director, "threatened_base_position", None) or getattr(
            army_director, "defense_target", None
        )
        for nexus in self.bot.townhalls.ready:
            if nexus.energy < 50:
                continue
            # Keep 50 energy available on a Nexus defending a severe attack for Mass Recall
            if (
                severe_base_defense
                and defense_focus is not None
                and nexus.distance_to(defense_focus) <= 15
                and nexus.energy < 100
            ):
                continue

            candidates = []
            # Priority 1: Upgrades & tech production (Forge, Twilight, Templar Archives, Robo Bay, Fleet Beacon, CyberCore, Robo)
            for unit_type in (
                UnitTypeId.FORGE,
                UnitTypeId.TWILIGHTCOUNCIL,
                UnitTypeId.TEMPLARARCHIVE,
                UnitTypeId.ROBOTICSBAY,
                UnitTypeId.FLEETBEACON,
                UnitTypeId.CYBERNETICSCORE,
                UnitTypeId.ROBOTICSFACILITY,
            ):
                candidates += [structure for structure in self.bot.structures(unit_type).ready if structure.is_powered]

            # Priority 2: Active Nexuses producing workers if not saturated
            if self.bot.supply_workers < 66:
                candidates += active_townhalls

            # Priority 3: Stargates / Warp Gates / Gateways
            for unit_type in (UnitTypeId.STARGATE, UnitTypeId.WARPGATE, UnitTypeId.GATEWAY):
                candidates += [structure for structure in self.bot.structures(unit_type).ready if structure.is_powered]

            for target in candidates:
                if target.tag in boosted or target.is_idle or target.has_buff(BuffId.CHRONOBOOSTENERGYCOST):
                    continue
                nexus(AbilityId.EFFECT_CHRONOBOOSTENERGYCOST, target)
                used_nexus_tags.add(nexus.tag)
                boosted.add(target.tag)
                break
        return used_nexus_tags

    async def handle_battery_overcharge(self, reserved_nexus_tags: set[int] | None = None):
        if self.bot.time - self.last_battery_recharge_time < 1.0:
            return
        threats = self.bot.threats()
        if not threats:
            return
        for battery in self.bot.structures(UnitTypeId.SHIELDBATTERY).ready:
            if threats.closer_than(15, battery):
                nexuses = [
                    nexus
                    for nexus in self.bot.townhalls.ready
                    if nexus.energy >= 100 and (reserved_nexus_tags is None or nexus.tag not in reserved_nexus_tags)
                ]
                if not nexuses:
                    return
                available_abilities = await self.bot.get_available_abilities(nexuses)
                for nexus, abilities in zip(nexuses, available_abilities):
                    if AbilityId.ENERGYRECHARGE_ENERGYRECHARGE in abilities:
                        nexus(AbilityId.ENERGYRECHARGE_ENERGYRECHARGE)
                        self.last_battery_recharge_time = self.bot.time
                        return

    def calculate_supply_buffer(self) -> tuple[int, int]:
        """Dynamic supply and parallel-pylon buffers based on live production throughput."""
        gate_count = self.bot.structures({UnitTypeId.GATEWAY, UnitTypeId.WARPGATE}).amount
        robo_count = self.bot.structures(UnitTypeId.ROBOTICSFACILITY).amount
        stargate_count = self.bot.structures(UnitTypeId.STARGATE).amount
        nexus_count = self.bot.townhalls.ready.amount
        throughput = gate_count * 2 + robo_count * 3 + stargate_count * 4 + nexus_count
        if not isinstance(throughput, (int, float)):
            throughput = 6
        supply_buffer = max(6, min(24, int(throughput)))
        pylon_buffer = 3 if supply_buffer >= 18 else (2 if supply_buffer >= 10 else 1)
        return supply_buffer, pylon_buffer

    async def build_pylons(self):
        if not self.bot.townhalls.ready or self.bot.supply_cap >= 200:
            return

        supply_buffer, pylon_buffer = self.calculate_supply_buffer()

        if self.bot.supply_left >= supply_buffer or self.bot.already_pending(UnitTypeId.PYLON) >= pylon_buffer:
            return

        if self.bot.can_afford(UnitTypeId.PYLON):
            base = self._pick_stable_base()
            if base is not None:
                await self.bot.build(
                    UnitTypeId.PYLON,
                    near=base.position.towards(self.bot.game_info.map_center, 6),
                    placement_step=4,
                )

    async def build_tech_and_production(self):
        if not self.bot.townhalls.ready:
            return

        pylons_ready = self.bot.structures(UnitTypeId.PYLON).ready
        if not pylons_ready:
            if (
                not self.bot.structures(UnitTypeId.PYLON)
                and not self.bot.already_pending(UnitTypeId.PYLON)
                and self.bot.can_afford(UnitTypeId.PYLON)
            ):
                await self.bot.build(UnitTypeId.PYLON, near=self.bot.start_location.towards(self.bot.game_info.map_center, 5))
            return

        pylon = pylons_ready.closest_to(self.bot.start_location)
        ready_bases = self.bot.townhalls.ready.amount

        # Morph idle Gateways to Warp Gates once Warp Gate research finishes
        if UpgradeId.WARPGATERESEARCH in self.bot.state.upgrades:
            for gateway in self.bot.structures(UnitTypeId.GATEWAY).ready.idle:
                if gateway.is_powered:
                    gateway(AbilityId.MORPH_WARPGATE)

        # 1. Gateway 1
        gates = self.bot.structures({UnitTypeId.GATEWAY, UnitTypeId.WARPGATE})
        if not gates and self.bot.can_afford(UnitTypeId.GATEWAY) and not self.bot.already_pending(UnitTypeId.GATEWAY):
            await self.bot.build(UnitTypeId.GATEWAY, near=pylon, placement_step=3)
            return

        # 2. Cybernetics Core
        if gates.ready and not self.bot.structures(UnitTypeId.CYBERNETICSCORE):
            if self.bot.can_afford(UnitTypeId.CYBERNETICSCORE) and not self.bot.already_pending(UnitTypeId.CYBERNETICSCORE):
                await self.bot.build(UnitTypeId.CYBERNETICSCORE, near=pylon, placement_step=3)
                return

        cyber = self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready.filter(lambda structure: structure.is_powered)
        if not cyber:
            return

        # 3. Defensive Shield Battery at expansions (prevent spam, count all, guard proximity, apply cooldown)
        batteries = self.bot.structures(UnitTypeId.SHIELDBATTERY)
        total_batteries = batteries.ready.amount + self.bot.already_pending(UnitTypeId.SHIELDBATTERY)
        strat = self.bot.strategy_manager

        max_batteries = min(max(1 if strat.early_shield_battery else 0, ready_bases - 1), 4)
        if total_batteries < max_batteries and self.bot.time - self.last_battery_build_time >= 20.0 and not self.bot.already_pending(UnitTypeId.SHIELDBATTERY):
            if self.can_afford_preserving_air(UnitTypeId.SHIELDBATTERY):
                expansion_bases = list(self.bot.townhalls.ready.sorted_by_distance_to(self.bot.start_location))
                expansion_bases.reverse()
                for exp_base in expansion_bases:
                    if batteries.closer_than(12, exp_base):
                        continue
                    pylons_near_exp = pylons_ready.closer_than(10, exp_base)
                    if pylons_near_exp and await self.bot.build(
                        UnitTypeId.SHIELDBATTERY,
                        near=pylons_near_exp.first,
                        placement_step=3,
                    ):
                        self.last_battery_build_time = self.bot.time
                        break

        # 4. Tech Branch: Twilight Council & Robotics Facility
        if not self.bot.structures(UnitTypeId.TWILIGHTCOUNCIL):
            if self.bot.can_afford(UnitTypeId.TWILIGHTCOUNCIL) and not self.bot.already_pending(UnitTypeId.TWILIGHTCOUNCIL):
                await self.bot.build(UnitTypeId.TWILIGHTCOUNCIL, near=pylon, placement_step=3)

        if not self.bot.structures(UnitTypeId.ROBOTICSFACILITY):
            if self.bot.can_afford(UnitTypeId.ROBOTICSFACILITY) and not self.bot.already_pending(UnitTypeId.ROBOTICSFACILITY):
                await self.bot.build(UnitTypeId.ROBOTICSFACILITY, near=pylon, placement_step=3)

        # 5. Forges for scaling ground upgrades (1 on 2 bases, 2 on 3+ bases for parallel weapons + armor)
        desired_forges = 2 if ready_bases >= 3 else (1 if ready_bases >= 2 else 0)
        forge_count = self.bot.structures(UnitTypeId.FORGE).amount + self.bot.already_pending(UnitTypeId.FORGE)
        if forge_count < desired_forges:
            if self.can_afford_preserving_air(UnitTypeId.FORGE) and not self.bot.already_pending(UnitTypeId.FORGE):
                await self.bot.build(UnitTypeId.FORGE, near=pylon, placement_step=3)

        # 6. Tech Scaling based on Strategy Manager recommendations:
        # Stargates are built only for air units the current composition will actually produce.
        unmet_tempests = max(
            0,
            strat.target_tempests
            - len(self.bot.units(UnitTypeId.TEMPEST))
            - self.bot.already_pending(UnitTypeId.TEMPEST),
        )
        unmet_carriers = max(
            0,
            strat.target_carriers
            - len(self.bot.units(UnitTypeId.CARRIER))
            - self.bot.already_pending(UnitTypeId.CARRIER),
        )
        unmet_voidrays = max(
            0,
            strat.target_voidrays
            - len(self.bot.units(UnitTypeId.VOIDRAY))
            - self.bot.already_pending(UnitTypeId.VOIDRAY),
        )
        unmet_air_units = unmet_tempests + unmet_carriers + unmet_voidrays
        desired_stargates = min(3, max(1, (unmet_air_units + 2) // 3), max(1, ready_bases - 1)) if unmet_air_units else 0
        if (
            desired_stargates > 0
            and self.bot.structures(UnitTypeId.STARGATE).ready.amount + self.bot.already_pending(UnitTypeId.STARGATE) < desired_stargates
            and ready_bases >= 2
        ):
            if self.bot.can_afford(UnitTypeId.STARGATE):
                await self.bot.build(UnitTypeId.STARGATE, near=pylon, placement_step=3)

        # Fleet Beacon for Tempests and Carriers
        needs_fleet_beacon = unmet_tempests > 0 or unmet_carriers > 0
        if needs_fleet_beacon and self.bot.structures(UnitTypeId.STARGATE).ready:
            if not self.bot.structures(UnitTypeId.FLEETBEACON):
                if self.bot.can_afford(UnitTypeId.FLEETBEACON) and not self.bot.already_pending(UnitTypeId.FLEETBEACON):
                    await self.bot.build(UnitTypeId.FLEETBEACON, near=pylon, placement_step=3)

        # Robotics Bay for Colossus thermal lance against heavy Bio or late game
        if (strat.threat_bio or strat.target_colossi > 0 or (ready_bases >= 3 and not strat.delay_third_base)) and self.bot.structures(UnitTypeId.ROBOTICSFACILITY).ready:
            if not self.bot.structures(UnitTypeId.ROBOTICSBAY):
                if self.bot.can_afford(UnitTypeId.ROBOTICSBAY) and not self.bot.already_pending(UnitTypeId.ROBOTICSBAY):
                    await self.bot.build(UnitTypeId.ROBOTICSBAY, near=pylon, placement_step=3)

        # Templar Archives once Twilight is ready for Storm and Archons
        if (strat.target_high_templars > 0 or strat.target_archons > 0 or strat.threat_bio or (ready_bases >= 3 and not strat.delay_third_base)) and self.bot.structures(UnitTypeId.TWILIGHTCOUNCIL).ready:
            if not self.bot.structures(UnitTypeId.TEMPLARARCHIVE):
                if self.bot.can_afford(UnitTypeId.TEMPLARARCHIVE) and not self.bot.already_pending(UnitTypeId.TEMPLARARCHIVE):
                    await self.bot.build(UnitTypeId.TEMPLARARCHIVE, near=pylon, placement_step=3)

        # Parallel Robotics Facilities for heavy Immortal / Colossus production when on 3+ bases
        robos = self.bot.structures(UnitTypeId.ROBOTICSFACILITY)
        if robos.amount < self.max_robos and ready_bases >= 3 and self.bot.vespene >= 200:
            if self.can_afford_preserving_air(UnitTypeId.ROBOTICSFACILITY) and not self.bot.already_pending(UnitTypeId.ROBOTICSFACILITY):
                await self.bot.build(UnitTypeId.ROBOTICSFACILITY, near=pylon, placement_step=3)

        # 7. Additional Gateways: Scale with bases, directives, and mineral bank
        desired_gates = min(self.max_gates, max(3, ready_bases * 3))
        if strat.prioritize_gateways and ready_bases <= 2:
            desired_gates = max(desired_gates, max(4, ready_bases * 2))

        if self.bot.minerals > 500:
            desired_gates = min(self.max_gates + 6, desired_gates + 3)

        if gates.ready.amount + self.bot.already_pending(UnitTypeId.GATEWAY) < desired_gates:
            if self.can_afford_preserving_air(UnitTypeId.GATEWAY):
                pylon_cand = self._pick_stable_pylon(pylons_ready)
                await self.bot.build(UnitTypeId.GATEWAY, near=pylon_cand, placement_step=3)

    async def research_upgrades(self):
        strat = self.bot.strategy_manager

        # 1. Cybernetics Core: Warp Gate
        researched_core_tags: set[int] = set()
        for core in self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready.idle:
            if not core.is_powered:
                continue
            if UpgradeId.WARPGATERESEARCH not in self.bot.state.upgrades:
                if self.can_afford_preserving_air(UpgradeId.WARPGATERESEARCH):
                    core.research(UpgradeId.WARPGATERESEARCH)
                    researched_core_tags.add(core.tag)
                    break

        # 2. Twilight Council: Blink -> Charge (always keep researching)
        for twilight in self.bot.structures(UnitTypeId.TWILIGHTCOUNCIL).ready.idle:
            if not twilight.is_powered:
                continue
            if UpgradeId.BLINKTECH not in self.bot.state.upgrades:
                if self.can_afford_preserving_air(UpgradeId.BLINKTECH):
                    twilight.research(UpgradeId.BLINKTECH)
            elif UpgradeId.CHARGE not in self.bot.state.upgrades:
                if self.can_afford_preserving_air(UpgradeId.CHARGE):
                    twilight.research(UpgradeId.CHARGE)

        # 3. Templar Archives: Psionic Storm
        for archives in self.bot.structures(UnitTypeId.TEMPLARARCHIVE).ready.idle:
            if not archives.is_powered:
                continue
            if UpgradeId.PSISTORMTECH not in self.bot.state.upgrades:
                if self.can_afford_preserving_air(UpgradeId.PSISTORMTECH):
                    archives.research(UpgradeId.PSISTORMTECH)

        # 4. Robotics Bay: Extended Thermal Lance
        for robo_bay in self.bot.structures(UnitTypeId.ROBOTICSBAY).ready.idle:
            if not robo_bay.is_powered:
                continue
            if UpgradeId.EXTENDEDTHERMALLANCE not in self.bot.state.upgrades:
                if self.can_afford_preserving_air(UpgradeId.EXTENDEDTHERMALLANCE):
                    robo_bay.research(UpgradeId.EXTENDEDTHERMALLANCE)

        # 5. Forge Upgrades: Weapons 1-3 -> Armor 1-3 -> Shields 1-3 (supports dual-forge parallelism)
        queued_forge_upgrades: set[UpgradeId] = set()
        for forge in self.bot.structures(UnitTypeId.FORGE).ready.idle:
            if not forge.is_powered:
                continue
            upgrades = self.bot.state.upgrades
            forge_order = [
                UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1,
                UpgradeId.PROTOSSGROUNDARMORSLEVEL1,
                UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2,
                UpgradeId.PROTOSSGROUNDARMORSLEVEL2,
                UpgradeId.PROTOSSGROUNDWEAPONSLEVEL3,
                UpgradeId.PROTOSSGROUNDARMORSLEVEL3,
                UpgradeId.PROTOSSSHIELDSLEVEL1,
                UpgradeId.PROTOSSSHIELDSLEVEL2,
                UpgradeId.PROTOSSSHIELDSLEVEL3,
            ]
            for upg in forge_order:
                if (
                    upg not in upgrades
                    and upg not in queued_forge_upgrades
                    and self.bot.already_pending_upgrade(upg) == 0
                    and self.can_afford_preserving_air(upg)
                ):
                    forge.research(upg)
                    queued_forge_upgrades.add(upg)
                    break

        # 6. Cybernetics Core Air Upgrades (if Skytoss/Air transition active)
        if (
            self.bot.structures({UnitTypeId.STARGATE, UnitTypeId.FLEETBEACON}).ready
            or strat.threat_heavy_air
            or strat.target_tempests > 0
            or strat.target_carriers > 0
        ):
            for cyber in self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready.idle:
                if cyber.tag in researched_core_tags or not cyber.is_powered:
                    continue
                upgrades = self.bot.state.upgrades
                air_order = [
                    UpgradeId.PROTOSSAIRWEAPONSLEVEL1,
                    UpgradeId.PROTOSSAIRARMORSLEVEL1,
                    UpgradeId.PROTOSSAIRWEAPONSLEVEL2,
                    UpgradeId.PROTOSSAIRARMORSLEVEL2,
                    UpgradeId.PROTOSSAIRWEAPONSLEVEL3,
                    UpgradeId.PROTOSSAIRARMORSLEVEL3,
                ]
                for upg in air_order:
                    if upg not in upgrades and self.can_afford_preserving_air(upg):
                        cyber.research(upg)
                        break

    async def train_and_warp_army(self):
        strat = self.bot.strategy_manager
        available_supply = self.bot.supply_left
        army_supply = self.bot.supply_army
        core_army_floor = max(24, len(self.bot.townhalls.ready) * 12)

        def can_train(unit_type: UnitTypeId) -> bool:
            return (
                self.bot.calculate_supply_cost(unit_type) <= available_supply
                and self.can_afford_preserving_air(unit_type)
            )

        def reserve_supply(unit_type: UnitTypeId):
            nonlocal available_supply, army_supply
            supply_cost = self.bot.calculate_supply_cost(unit_type)
            available_supply -= supply_cost
            army_supply += supply_cost

        # 1. Robotics Facility Production
        # - Always maintain desired Observers
        # - 1 Warp Prism for forward phasing
        # - Target Colossi if requested by strategy (e.g. against bio)
        # - Target Immortals for anti-armor / frontline punch
        obs_count = len(self.bot.units(UnitTypeId.OBSERVER)) + self.bot.already_pending(UnitTypeId.OBSERVER)
        has_prism = bool(self.bot.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING}) or self.bot.already_pending(UnitTypeId.WARPPRISM))
        has_robo_bay = bool(self.bot.structures(UnitTypeId.ROBOTICSBAY).ready)
        colossus_count = len(self.bot.units(UnitTypeId.COLOSSUS)) + self.bot.already_pending(UnitTypeId.COLOSSUS)

        immortal_count = len(self.bot.units(UnitTypeId.IMMORTAL)) + self.bot.already_pending(UnitTypeId.IMMORTAL)
        for robo in self.bot.structures(UnitTypeId.ROBOTICSFACILITY).ready.idle:
            if not robo.is_powered:
                continue
            if army_supply < core_army_floor:
                if (
                    has_robo_bay
                    and colossus_count < strat.target_colossi
                    and can_train(UnitTypeId.COLOSSUS)
                ):
                    robo.train(UnitTypeId.COLOSSUS)
                    reserve_supply(UnitTypeId.COLOSSUS)
                    colossus_count += 1
                    continue
                if immortal_count < strat.target_immortals and can_train(UnitTypeId.IMMORTAL):
                    robo.train(UnitTypeId.IMMORTAL)
                    reserve_supply(UnitTypeId.IMMORTAL)
                    immortal_count += 1
                    continue
            if obs_count < strat.desired_observers and can_train(UnitTypeId.OBSERVER):
                robo.train(UnitTypeId.OBSERVER)
                reserve_supply(UnitTypeId.OBSERVER)
                obs_count += 1
            elif not has_prism and can_train(UnitTypeId.WARPPRISM):
                robo.train(UnitTypeId.WARPPRISM)
                reserve_supply(UnitTypeId.WARPPRISM)
                has_prism = True
            elif (
                has_robo_bay
                and colossus_count < strat.target_colossi
                and can_train(UnitTypeId.COLOSSUS)
            ):
                robo.train(UnitTypeId.COLOSSUS)
                reserve_supply(UnitTypeId.COLOSSUS)
                colossus_count += 1
            elif immortal_count < strat.target_immortals and can_train(UnitTypeId.IMMORTAL):
                robo.train(UnitTypeId.IMMORTAL)
                reserve_supply(UnitTypeId.IMMORTAL)
                immortal_count += 1

        # 2. Stargate Production (Void Rays, Tempests, Carriers)
        voidray_count = len(self.bot.units(UnitTypeId.VOIDRAY)) + self.bot.already_pending(UnitTypeId.VOIDRAY)
        tempest_count = len(self.bot.units(UnitTypeId.TEMPEST)) + self.bot.already_pending(UnitTypeId.TEMPEST)
        carrier_count = len(self.bot.units(UnitTypeId.CARRIER)) + self.bot.already_pending(UnitTypeId.CARRIER)
        sentry_count = len(self.bot.units(UnitTypeId.SENTRY)) + self.bot.already_pending(UnitTypeId.SENTRY)
        has_fleet_beacon = bool(self.bot.structures(UnitTypeId.FLEETBEACON).ready)

        for sg in self.bot.structures(UnitTypeId.STARGATE).ready.idle:
            if not sg.is_powered:
                continue
            if has_fleet_beacon and tempest_count < strat.target_tempests and can_train(UnitTypeId.TEMPEST):
                sg.train(UnitTypeId.TEMPEST)
                reserve_supply(UnitTypeId.TEMPEST)
                tempest_count += 1
            elif has_fleet_beacon and carrier_count < strat.target_carriers and can_train(UnitTypeId.CARRIER):
                sg.train(UnitTypeId.CARRIER)
                reserve_supply(UnitTypeId.CARRIER)
                carrier_count += 1
            elif voidray_count < strat.target_voidrays and can_train(UnitTypeId.VOIDRAY):
                sg.train(UnitTypeId.VOIDRAY)
                reserve_supply(UnitTypeId.VOIDRAY)
                voidray_count += 1

        # 3. Warp Gate / Gateway Army Composition Selection
        # Calculate total combat supply and current Zealot share including all tech types
        combat_units = self.bot.units({
            UnitTypeId.STALKER,
            UnitTypeId.ZEALOT,
            UnitTypeId.IMMORTAL,
            UnitTypeId.COLOSSUS,
            UnitTypeId.ARCHON,
            UnitTypeId.HIGHTEMPLAR,
            UnitTypeId.VOIDRAY,
            UnitTypeId.TEMPEST,
            UnitTypeId.CARRIER,
            UnitTypeId.SENTRY,
        })
        total_combat_count = len(combat_units)
        zealot_count = len(self.bot.units(UnitTypeId.ZEALOT)) + self.bot.already_pending(UnitTypeId.ZEALOT)
        stalker_count = len(self.bot.units(UnitTypeId.STALKER)) + self.bot.already_pending(UnitTypeId.STALKER)
        threat_heavy_air = getattr(strat, "threat_heavy_air", False)
        has_blink = UpgradeId.BLINKTECH in self.bot.state.upgrades
        blink_needed = has_blink and (
            getattr(strat, "threat_siege_tanks", False)
            or getattr(strat, "threat_lurkers", False)
        )
        stalker_target = strat.target_stalkers + (4 if threat_heavy_air else 2 if blink_needed else 0)
        has_counter_tech = bool(
            self.bot.structures(UnitTypeId.ROBOTICSFACILITY).ready
            or self.bot.structures(UnitTypeId.TEMPLARARCHIVE).ready
        )
        ground_counter_threat = (
            getattr(strat, "threat_bio", False)
            or getattr(strat, "threat_mech_armored", False)
            or getattr(strat, "threat_siege_tanks", False)
        )
        if has_counter_tech and ground_counter_threat:
            if threat_heavy_air:
                stalker_ratio = 0.60
            elif blink_needed:
                stalker_ratio = 0.50
            elif getattr(strat, "threat_bio", False) or getattr(strat, "threat_mech_armored", False):
                stalker_ratio = 0.40
            else:
                stalker_ratio = 0.50
            stalker_target = min(stalker_target, max(6, ceil(total_combat_count * stalker_ratio)))
        anti_air_recovery = (
            threat_heavy_air
            and army_supply < core_army_floor
            and stalker_count < max(stalker_target, 8)
        )

        def can_add_zealot() -> bool:
            next_zealot_share = (zealot_count + 1) / max(1, total_combat_count + 1)
            mineral_bank_fallback = self.bot.minerals >= 2000 and army_supply < 180
            return (
                (next_zealot_share <= strat.max_zealot_share and (
                    stalker_count >= stalker_target or self.bot.vespene < 100
                ))
                or (total_combat_count < 2 and zealot_count < 2)
                or mineral_bank_fallback
            )

        has_archives = bool(self.bot.structures(UnitTypeId.TEMPLARARCHIVE).ready)
        high_templars = self.bot.units(UnitTypeId.HIGHTEMPLAR)
        morphing_templars = sum(
            1
            for templar in high_templars
            if any(order.ability.id == AbilityId.MORPH_ARCHON for order in templar.orders)
        )
        ht_count = len(high_templars) + self.bot.already_pending(UnitTypeId.HIGHTEMPLAR)
        archon_count = len(self.bot.units(UnitTypeId.ARCHON)) + self.bot.already_pending(UnitTypeId.ARCHON)
        archon_count += morphing_templars // 2
        get_effective_archon_target = getattr(strat, "get_effective_archon_target", None)
        target_archons = get_effective_archon_target() if callable(get_effective_archon_target) else strat.target_archons
        target_templars_for_production = strat.target_high_templars + max(0, target_archons - archon_count) * 2

        ready_warp_gates = self.bot.structures(UnitTypeId.WARPGATE).ready
        warp_gates = ready_warp_gates.filter(lambda gate: gate.is_powered) if ready_warp_gates else []
        if warp_gates:
            target_pos = self.get_warp_target()
            if target_pos:
                # Batch RPC query: get available abilities for all warp gates in a single RPC
                all_abilities = await self.bot.get_available_abilities(warp_gates)

                # Keep track of used placement coordinates so warp-ins are spaced out and don't collide
                used_placements: list[Point2] = []

                for wg, abilities in zip(warp_gates, all_abilities):
                    # A. High Templar with Storm against bio / clumps
                    if (
                        has_archives
                        and ht_count < target_templars_for_production
                        and can_train(UnitTypeId.HIGHTEMPLAR)
                        and AbilityId.WARPGATETRAIN_HIGHTEMPLAR in abilities
                    ):
                        pos = self._warp_candidate_position(target_pos, len(used_placements))
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_HIGHTEMPLAR, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.HIGHTEMPLAR, placement)
                            reserve_supply(UnitTypeId.HIGHTEMPLAR)
                            used_placements.append(placement)
                            ht_count += 1
                            continue

                    # B. Sentry for Guardian Shield (1 support sentry if gas permits)
                    if sentry_count < 1 and self.bot.vespene >= 150 and can_train(UnitTypeId.SENTRY) and AbilityId.WARPGATETRAIN_SENTRY in abilities:
                        pos = self._warp_candidate_position(target_pos, len(used_placements))
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_SENTRY, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.SENTRY, placement)
                            reserve_supply(UnitTypeId.SENTRY)
                            sentry_count += 1
                            used_placements.append(placement)
                            continue

                    # C. Stalker as primary ranged unit, with a small buffer beyond the composition target
                    can_warp_stalker = (
                        (stalker_count < stalker_target or anti_air_recovery)
                        and can_train(UnitTypeId.STALKER)
                        and AbilityId.WARPGATETRAIN_STALKER in abilities
                    )
                    if can_warp_stalker:
                        pos = self._warp_candidate_position(target_pos, len(used_placements))
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_STALKER, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.STALKER, placement)
                            reserve_supply(UnitTypeId.STALKER)
                            used_placements.append(placement)
                            stalker_count += 1
                            total_combat_count += 1
                            continue

                    # D. Zealot: Fill the mineral-side composition without exceeding the army share target
                    if can_add_zealot() and AbilityId.WARPGATETRAIN_ZEALOT in abilities and can_train(UnitTypeId.ZEALOT):
                        pos = self._warp_candidate_position(target_pos, len(used_placements))
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_ZEALOT, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.ZEALOT, placement)
                            reserve_supply(UnitTypeId.ZEALOT)
                            used_placements.append(placement)
                            zealot_count += 1
                            total_combat_count += 1

        # Standard Gateways (only before Warp Gate research finishes to avoid canceling MORPH_WARPGATE)
        if UpgradeId.WARPGATERESEARCH not in self.bot.state.upgrades:
            for gate in self.bot.structures(UnitTypeId.GATEWAY).ready.idle:
                if not gate.is_powered:
                    continue
                if (
                    (stalker_count < stalker_target or anti_air_recovery)
                    and can_train(UnitTypeId.STALKER)
                    and self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready
                ):
                    gate.train(UnitTypeId.STALKER)
                    reserve_supply(UnitTypeId.STALKER)
                    stalker_count += 1
                    total_combat_count += 1
                elif can_add_zealot() and can_train(UnitTypeId.ZEALOT):
                    gate.train(UnitTypeId.ZEALOT)
                    reserve_supply(UnitTypeId.ZEALOT)
                    zealot_count += 1
                    total_combat_count += 1

    def get_warp_target(self):
        pylons = self.bot.structures(UnitTypeId.PYLON).ready
        army_director = getattr(self.bot, "army_director", None)

        # Emergency defense: warp reinforcements directly at the threatened base
        if army_director is not None and getattr(army_director, "base_defense_active", False) and pylons:
            defense_pos = getattr(army_director, "threatened_base_position", None) or getattr(
                army_director, "defense_target", None
            )
            if isinstance(defense_pos, Point2):
                nearby_pylons = pylons.closer_than(22, defense_pos)
                if nearby_pylons:
                    return nearby_pylons.closest_to(defense_pos).position

        # Prefer phased warp prism for frontline warp-in if attacking
        phased_prism = self.bot.units(UnitTypeId.WARPPRISMPHASING).ready
        if army_director is not None and army_director.attacking and phased_prism:
            return phased_prism.first.position

        # Otherwise warp at the closest powered pylon to the enemy
        if not pylons:
            return None
        scout = getattr(self.bot, "scout_manager", None)
        enemy_main = scout.get_enemy_main_location() if scout is not None else None
        if not isinstance(enemy_main, Point2):
            enemy_starts = self.bot.enemy_start_locations or []
            enemy_main = enemy_starts[0] if len(enemy_starts) == 1 else self.bot.game_info.map_center
        return pylons.closest_to(enemy_main).position
