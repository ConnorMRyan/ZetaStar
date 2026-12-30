from __future__ import annotations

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

    async def on_step(self, iteration: int):
        self.handle_chrono_boost()
        self.handle_battery_overcharge()
        await self.build_pylons()
        await self.build_tech_and_production()
        await self.research_upgrades()
        await self.train_and_warp_army()

    def handle_chrono_boost(self):
        boosted: set[int] = set()
        for nexus in self.bot.townhalls.ready:
            if nexus.energy < 50:
                continue

            candidates = []
            # Priority 1: Upgrades (Forge, Twilight, Templar Archives, CyberCore)
            for unit_type in (
                UnitTypeId.FORGE,
                UnitTypeId.TWILIGHTCOUNCIL,
                UnitTypeId.TEMPLARARCHIVE,
                UnitTypeId.CYBERNETICSCORE,
                UnitTypeId.ROBOTICSFACILITY,
            ):
                candidates += self.bot.structures(unit_type).ready

            # Priority 2: Worker production if not saturated
            if self.bot.supply_workers < 66:
                candidates += self.bot.townhalls.ready

            # Priority 3: Gateways / Stargates
            candidates += self.bot.structures(UnitTypeId.GATEWAY).ready
            candidates += self.bot.structures(UnitTypeId.STARGATE).ready

            for target in candidates:
                if target.tag in boosted or target.is_idle or target.has_buff(BuffId.CHRONOBOOSTENERGYCOST):
                    continue
                nexus(AbilityId.EFFECT_CHRONOBOOSTENERGYCOST, target)
                boosted.add(target.tag)
                break

    def handle_battery_overcharge(self):
        threats = self.bot.threats()
        if not threats:
            return
        for battery in self.bot.structures(UnitTypeId.SHIELDBATTERY).ready:
            if threats.closer_than(15, battery):
                for nexus in self.bot.townhalls.ready:
                    if nexus.energy >= 50 and not battery.has_buff(BuffId.BATTERYOVERCHARGE):
                        nexus(AbilityId.BATTERYOVERCHARGE_BATTERYOVERCHARGE, battery)
                        return

    async def build_pylons(self):
        if not self.bot.townhalls.ready or self.bot.supply_cap >= 200:
            return

        gate_count = self.bot.structures({UnitTypeId.GATEWAY, UnitTypeId.WARPGATE}).amount
        is_large_army = gate_count >= 4 or self.bot.supply_used > 80

        supply_buffer = 12 if is_large_army else 6
        pylon_buffer = 2 if is_large_army else 1

        if self.bot.supply_left >= supply_buffer or self.bot.already_pending(UnitTypeId.PYLON) >= pylon_buffer:
            return

        if self.bot.can_afford(UnitTypeId.PYLON):
            base = self.bot.townhalls.ready.random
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
            if not self.bot.structures(UnitTypeId.PYLON) and self.bot.can_afford(UnitTypeId.PYLON):
                await self.bot.build(UnitTypeId.PYLON, near=self.bot.start_location.towards(self.bot.game_info.map_center, 5))
            return

        pylon = pylons_ready.closest_to(self.bot.start_location)
        ready_bases = self.bot.townhalls.ready.amount

        # Morph idle Gateways to Warp Gates once Warp Gate research finishes
        if UpgradeId.WARPGATERESEARCH in self.bot.state.upgrades:
            for gateway in self.bot.structures(UnitTypeId.GATEWAY).ready.idle:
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

        cyber = self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready
        if not cyber:
            return

        # 3. Defensive Shield Battery at expansions (prevent spam, count all, guard proximity, apply cooldown)
        batteries = self.bot.structures(UnitTypeId.SHIELDBATTERY)
        total_batteries = batteries.amount + self.bot.already_pending(UnitTypeId.SHIELDBATTERY)
        strat = self.bot.strategy_manager

        max_batteries = min(max(1 if strat.early_shield_battery else 0, ready_bases - 1), 2)
        if total_batteries < max_batteries and self.bot.time - self.last_battery_build_time >= 20.0 and not self.bot.already_pending(UnitTypeId.SHIELDBATTERY):
            if self.bot.can_afford(UnitTypeId.SHIELDBATTERY):
                exp_base = self.bot.townhalls.ready.furthest_to(self.bot.start_location)
                pylons_near_exp = pylons_ready.closer_than(10, exp_base)
                if pylons_near_exp:
                    pylon_spot = pylons_near_exp.first
                    existing_near = batteries.closer_than(12, exp_base)
                    if not existing_near:
                        await self.bot.build(UnitTypeId.SHIELDBATTERY, near=pylon_spot, placement_step=3)
                        self.last_battery_build_time = self.bot.time

        # 4. Tech Branch: Twilight Council & Robotics Facility
        if not self.bot.structures(UnitTypeId.TWILIGHTCOUNCIL):
            if self.bot.can_afford(UnitTypeId.TWILIGHTCOUNCIL) and not self.bot.already_pending(UnitTypeId.TWILIGHTCOUNCIL):
                await self.bot.build(UnitTypeId.TWILIGHTCOUNCIL, near=pylon, placement_step=3)

        if not self.bot.structures(UnitTypeId.ROBOTICSFACILITY):
            if self.bot.can_afford(UnitTypeId.ROBOTICSFACILITY) and not self.bot.already_pending(UnitTypeId.ROBOTICSFACILITY):
                await self.bot.build(UnitTypeId.ROBOTICSFACILITY, near=pylon, placement_step=3)

        # 5. Forge for scaling ground upgrades (keep upgrades continuous)
        if not self.bot.structures(UnitTypeId.FORGE) and ready_bases >= 2:
            if self.bot.can_afford(UnitTypeId.FORGE) and not self.bot.already_pending(UnitTypeId.FORGE):
                await self.bot.build(UnitTypeId.FORGE, near=pylon, placement_step=3)

        # 6. Tech Scaling based on Strategy Manager recommendations:
        # Stargate for Air counters, Tempests, Carriers, or Skytoss transition (scale to 2-3 on 3+ bases)
        needs_stargate = (
            strat.threat_heavy_air
            or strat.target_tempests > 0
            or strat.target_carriers > 0
            or strat.target_voidrays > 0
            or (ready_bases >= 3 and self.bot.vespene >= 300)
        )
        desired_stargates = 0
        if needs_stargate:
            desired_stargates = 3 if ready_bases >= 4 else (2 if ready_bases >= 3 else 1)
        if (
            desired_stargates > 0
            and self.bot.structures(UnitTypeId.STARGATE).amount + self.bot.already_pending(UnitTypeId.STARGATE) < desired_stargates
            and ready_bases >= 2
        ):
            if self.bot.can_afford(UnitTypeId.STARGATE):
                await self.bot.build(UnitTypeId.STARGATE, near=pylon, placement_step=3)

        # Fleet Beacon for Tempests and Carriers
        needs_fleet_beacon = (
            strat.target_tempests > 0
            or strat.target_carriers > 0
            or (ready_bases >= 3 and self.bot.vespene >= 300)
        )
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
            if self.bot.can_afford(UnitTypeId.ROBOTICSFACILITY) and not self.bot.already_pending(UnitTypeId.ROBOTICSFACILITY):
                await self.bot.build(UnitTypeId.ROBOTICSFACILITY, near=pylon, placement_step=3)

        # 7. Additional Gateways: Scale with bases, directives, and mineral bank
        if strat.prioritize_gateways and ready_bases <= 2:
            desired_gates = max(4, ready_bases * 2)
        else:
            desired_gates = min(self.max_gates, max(3, ready_bases * 3))

        if self.bot.minerals > 500:
            desired_gates = min(self.max_gates + 6, desired_gates + 3)

        if gates.amount + self.bot.already_pending(UnitTypeId.GATEWAY) < desired_gates:
            if self.bot.can_afford(UnitTypeId.GATEWAY):
                pylon_cand = pylons_ready.random
                await self.bot.build(UnitTypeId.GATEWAY, near=pylon_cand, placement_step=3)

    async def research_upgrades(self):
        strat = self.bot.strategy_manager

        # 1. Cybernetics Core: Warp Gate
        for core in self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready.idle:
            if UpgradeId.WARPGATERESEARCH not in self.bot.state.upgrades:
                if self.bot.can_afford(UpgradeId.WARPGATERESEARCH):
                    core.research(UpgradeId.WARPGATERESEARCH)

        # 2. Twilight Council: Blink -> Charge (always keep researching)
        for twilight in self.bot.structures(UnitTypeId.TWILIGHTCOUNCIL).ready.idle:
            if UpgradeId.BLINKTECH not in self.bot.state.upgrades:
                if self.bot.can_afford(UpgradeId.BLINKTECH):
                    twilight.research(UpgradeId.BLINKTECH)
            elif UpgradeId.CHARGE not in self.bot.state.upgrades:
                if self.bot.can_afford(UpgradeId.CHARGE):
                    twilight.research(UpgradeId.CHARGE)

        # 3. Templar Archives: Psionic Storm
        for archives in self.bot.structures(UnitTypeId.TEMPLARARCHIVE).ready.idle:
            if UpgradeId.PSISTORMTECH not in self.bot.state.upgrades:
                if self.bot.can_afford(UpgradeId.PSISTORMTECH):
                    archives.research(UpgradeId.PSISTORMTECH)

        # 4. Robotics Bay: Extended Thermal Lance
        for robo_bay in self.bot.structures(UnitTypeId.ROBOTICSBAY).ready.idle:
            if UpgradeId.EXTENDEDTHERMALLANCE not in self.bot.state.upgrades:
                if self.bot.can_afford(UpgradeId.EXTENDEDTHERMALLANCE):
                    robo_bay.research(UpgradeId.EXTENDEDTHERMALLANCE)

        # 5. Forge Upgrades: Weapons 1-3 -> Armor 1-3 -> Shields 1-3 (kept running continuously)
        for forge in self.bot.structures(UnitTypeId.FORGE).ready.idle:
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
                if upg not in upgrades and self.bot.can_afford(upg):
                    forge.research(upg)
                    break

        # 6. Cybernetics Core Air Upgrades (if Skytoss/Air transition active)
        if (
            self.bot.structures({UnitTypeId.STARGATE, UnitTypeId.FLEETBEACON}).ready
            or strat.threat_heavy_air
            or strat.target_tempests > 0
            or strat.target_carriers > 0
        ):
            for cyber in self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready.idle:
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
                    if upg not in upgrades and self.bot.can_afford(upg):
                        cyber.research(upg)
                        break

    async def train_and_warp_army(self):
        strat = self.bot.strategy_manager

        # 1. Robotics Facility Production
        # - Always maintain desired Observers
        # - 1 Warp Prism for forward phasing
        # - Target Colossi if requested by strategy (e.g. against bio)
        # - Target Immortals for anti-armor / frontline punch
        obs_count = len(self.bot.units(UnitTypeId.OBSERVER)) + self.bot.already_pending(UnitTypeId.OBSERVER)
        has_prism = bool(self.bot.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING}) or self.bot.already_pending(UnitTypeId.WARPPRISM))
        has_robo_bay = bool(self.bot.structures(UnitTypeId.ROBOTICSBAY).ready)
        colossus_count = len(self.bot.units(UnitTypeId.COLOSSUS)) + self.bot.already_pending(UnitTypeId.COLOSSUS)

        for robo in self.bot.structures(UnitTypeId.ROBOTICSFACILITY).ready.idle:
            if obs_count < strat.desired_observers and self.bot.can_afford(UnitTypeId.OBSERVER):
                robo.train(UnitTypeId.OBSERVER)
                obs_count += 1
            elif not has_prism and self.bot.can_afford(UnitTypeId.WARPPRISM):
                robo.train(UnitTypeId.WARPPRISM)
                has_prism = True
            elif (
                has_robo_bay
                and colossus_count < strat.target_colossi
                and self.bot.can_afford(UnitTypeId.COLOSSUS)
            ):
                robo.train(UnitTypeId.COLOSSUS)
                colossus_count += 1
            elif self.bot.can_afford(UnitTypeId.IMMORTAL):
                robo.train(UnitTypeId.IMMORTAL)

        # 2. Stargate Production (Void Rays, Tempests, Carriers)
        voidray_count = len(self.bot.units(UnitTypeId.VOIDRAY)) + self.bot.already_pending(UnitTypeId.VOIDRAY)
        tempest_count = len(self.bot.units(UnitTypeId.TEMPEST)) + self.bot.already_pending(UnitTypeId.TEMPEST)
        carrier_count = len(self.bot.units(UnitTypeId.CARRIER)) + self.bot.already_pending(UnitTypeId.CARRIER)
        has_fleet_beacon = bool(self.bot.structures(UnitTypeId.FLEETBEACON).ready)

        for sg in self.bot.structures(UnitTypeId.STARGATE).ready.idle:
            if has_fleet_beacon and tempest_count < strat.target_tempests and self.bot.can_afford(UnitTypeId.TEMPEST):
                sg.train(UnitTypeId.TEMPEST)
                tempest_count += 1
            elif has_fleet_beacon and carrier_count < strat.target_carriers and self.bot.can_afford(UnitTypeId.CARRIER):
                sg.train(UnitTypeId.CARRIER)
                carrier_count += 1
            elif voidray_count < strat.target_voidrays and self.bot.can_afford(UnitTypeId.VOIDRAY):
                sg.train(UnitTypeId.VOIDRAY)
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
        zealot_count = len(self.bot.units(UnitTypeId.ZEALOT))
        stalker_count = len(self.bot.units(UnitTypeId.STALKER))
        current_zealot_share = (zealot_count / max(1, total_combat_count))

        has_storm = UpgradeId.PSISTORMTECH in self.bot.state.upgrades
        has_archives = bool(self.bot.structures(UnitTypeId.TEMPLARARCHIVE).ready)
        ht_count = len(self.bot.units(UnitTypeId.HIGHTEMPLAR))

        # Gas budgeting: Check if gas is needed for high-priority tech/upgrades before spending on Stalkers
        upgrades = self.bot.state.upgrades
        gas_needed_for_upgrades = (
            (UpgradeId.BLINKTECH not in upgrades and bool(self.bot.structures(UnitTypeId.TWILIGHTCOUNCIL).ready))
            or (UpgradeId.PSISTORMTECH not in upgrades and has_archives)
            or (UpgradeId.EXTENDEDTHERMALLANCE not in upgrades and bool(self.bot.structures(UnitTypeId.ROBOTICSBAY).ready))
            or (UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1 not in upgrades and bool(self.bot.structures(UnitTypeId.FORGE).ready))
            or (UpgradeId.PROTOSSGROUNDARMORSLEVEL1 not in upgrades and bool(self.bot.structures(UnitTypeId.FORGE).ready))
        )
        # Hold gas for active tech/upgrades even when floating ~150-200 gas
        saving_gas_for_tech = gas_needed_for_upgrades and self.bot.vespene < 225

        warp_gates = self.bot.structures(UnitTypeId.WARPGATE).ready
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
                        and (has_storm or self.bot.time > 420)
                        and ht_count < strat.target_high_templars
                        and self.bot.can_afford(UnitTypeId.HIGHTEMPLAR)
                        and AbilityId.WARPGATETRAIN_HIGHTEMPLAR in abilities
                    ):
                        pos = target_pos.random_on_distance(2 + len(used_placements) * 0.8)
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_HIGHTEMPLAR, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.HIGHTEMPLAR, placement)
                            used_placements.append(placement)
                            ht_count += 1
                            continue

                    # B. Sentry for Guardian Shield (1 support sentry if gas permits)
                    sentry_count = len(self.bot.units(UnitTypeId.SENTRY))
                    if sentry_count < 1 and self.bot.vespene >= 150 and self.bot.can_afford(UnitTypeId.SENTRY) and AbilityId.WARPGATETRAIN_SENTRY in abilities:
                        pos = target_pos.random_on_distance(2 + len(used_placements) * 0.8)
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_SENTRY, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.SENTRY, placement)
                            used_placements.append(placement)
                            continue

                    # C. Stalker as primary ranged unit (respecting target_stalkers cap and gas budgeting)
                    can_warp_stalker = (
                        stalker_count < strat.target_stalkers
                        and not saving_gas_for_tech
                        and self.bot.can_afford(UnitTypeId.STALKER)
                        and AbilityId.WARPGATETRAIN_STALKER in abilities
                    )
                    if can_warp_stalker:
                        pos = target_pos.random_on_distance(2 + len(used_placements) * 0.8)
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_STALKER, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.STALKER, placement)
                            used_placements.append(placement)
                            stalker_count += 1
                            continue

                    # D. Zealot: As capped share of the army, frontline mineral dump, or when Stalker cap reached
                    can_add_zealot = (
                        current_zealot_share < strat.max_zealot_share
                        or (stalker_count >= strat.target_stalkers and self.bot.minerals >= 100)
                        or (self.bot.minerals > 400 and self.bot.vespene < 100)
                        or (total_combat_count < 3 and zealot_count < 2)
                    )
                    if can_add_zealot and AbilityId.WARPGATETRAIN_ZEALOT in abilities and self.bot.can_afford(UnitTypeId.ZEALOT):
                        pos = target_pos.random_on_distance(2 + len(used_placements) * 0.8)
                        placement = await self.bot.find_placement(AbilityId.WARPGATETRAIN_ZEALOT, pos, placement_step=1)
                        if placement and not any(placement.distance_to(p) < 1.0 for p in used_placements):
                            wg.warp_in(UnitTypeId.ZEALOT, placement)
                            used_placements.append(placement)
                            zealot_count += 1
                            total_combat_count += 1
                            current_zealot_share = (zealot_count / total_combat_count)

        # Standard Gateways (only before Warp Gate research finishes to avoid canceling MORPH_WARPGATE)
        if UpgradeId.WARPGATERESEARCH not in self.bot.state.upgrades:
            for gate in self.bot.structures(UnitTypeId.GATEWAY).ready.idle:
                if self.bot.can_afford(UnitTypeId.STALKER) and self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready:
                    gate.train(UnitTypeId.STALKER)
                elif (
                    self.bot.can_afford(UnitTypeId.ZEALOT)
                    and (current_zealot_share < strat.max_zealot_share or total_combat_count < 3)
                    and (not self.bot.structures(UnitTypeId.CYBERNETICSCORE).ready or self.bot.minerals > 350)
                ):
                    gate.train(UnitTypeId.ZEALOT)
                    zealot_count += 1
                    total_combat_count += 1
                    current_zealot_share = (zealot_count / total_combat_count)

    def get_warp_target(self):
        # Prefer phased warp prism for frontline warp-in if attacking
        phased_prism = self.bot.units(UnitTypeId.WARPPRISMPHASING).ready
        if self.bot.army_director.attacking and phased_prism:
            return phased_prism.first.position

        # Otherwise warp at the closest powered pylon to the enemy
        pylons = self.bot.structures(UnitTypeId.PYLON).ready
        if not pylons:
            return None
        return pylons.closest_to(self.bot.enemy_start_locations[0]).position
