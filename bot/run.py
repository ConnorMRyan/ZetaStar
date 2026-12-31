import os


from sc2 import maps
from sc2.bot_ai import BotAI
from sc2.data import Difficulty, Race
from sc2.ids.ability_id import AbilityId
from sc2.ids.buff_id import BuffId
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.main import run_game
from sc2.player import Bot, Computer
from sc2.position import Point2
from sc2.unit import Unit, UnitOrder
from sc2.units import Units

_orig_from_proto = UnitOrder.from_proto

@classmethod
def _safe_from_proto(cls, proto, bot_object):
    if proto.ability_id not in bot_object.game_data.abilities:
        target = None
        if proto.HasField("target_world_space_pos"):
            target = Point2.from_proto(proto.target_world_space_pos)
        elif proto.HasField("target_unit_tag"):
            target = proto.target_unit_tag
        return cls(bot_object.game_data.abilities[1], target, proto.progress)
    return _orig_from_proto(proto, bot_object)

UnitOrder.from_proto = _safe_from_proto

MAX_WORKERS = 66
MAX_BASES = 3
MAX_GATES = 8
ATTACK_SUPPLY = 20    # dynamic power check baseline
RETREAT_SUPPLY = 6
IGNORED = {UnitTypeId.LARVA, UnitTypeId.EGG}


class BlinkyBoy(BotAI):
    def __init__(self):
        super().__init__()
        self.attacking = False
        self.blink_announced = False
        self.prism_announced = False
        self.scout_tag: int | None = None
        self.damage_queued: dict[int, float] = {}  # focus-fire bookkeeping, per step
        self.search_points: list[Point2] = []

    async def on_start(self):
        await self.chat_send("GL HF. Initializing neural micro core...")

    async def on_step(self, iteration: int):
        self.damage_queued.clear()

        await self.distribute_workers()
        await self.scout_enemy()
        self.handle_chrono_boost()
        self.handle_battery_overcharge()
        self.build_workers()
        await self.build_pylons()
        await self.expand()
        self.build_assimilators()
        await self.build_production_and_tech()
        await self.train_army()
        self.micro_observer()
        self.micro_warp_prism()
        self.micro_immortals()
        self.micro_zealots()
        await self.micro_stalkers()

        if not self.blink_announced and UpgradeId.BLINKTECH in self.state.upgrades:
            self.blink_announced = True
            await self.chat_send("Blink online. Your targeting just became obsolete.")

        if not self.prism_announced and self.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING}):
            self.prism_announced = True
            await self.chat_send("Warp Prism deployed. Good luck killing a single Stalker.")

    # ---------------- Scouting ----------------

    async def scout_enemy(self):
        if not self.enemy_start_locations:
            return
        enemy_base = self.enemy_start_locations[0]

        # Send an early probe scout around 19 workers
        if self.supply_workers >= 19 and self.scout_tag is None:
            probes = self.workers.gathering
            if probes:
                scout = probes.closest_to(self.start_location)
                self.scout_tag = scout.tag

        if self.scout_tag is not None:
            scout = self.workers.find_by_tag(self.scout_tag)
            if not scout:
                self.scout_tag = None
                return

            threats = self.threats()
            close_threats = threats.closer_than(6, scout)
            if scout.shield_health_percentage < 0.5 or close_threats:
                # Flee back towards base if attacked
                scout.move(self.retreat_point(scout, threats, step=5))
            elif scout.distance_to(enemy_base) > 8:
                scout.move(enemy_base)
            else:
                # Patrol around expansions
                expansions = [p for p in self.expansion_locations_list if p.distance_to(enemy_base) < 35]
                if expansions:
                    patrol_target = expansions[int(self.time) % len(expansions)]
                    scout.move(patrol_target)

    # ---------------- Economy ----------------

    def handle_chrono_boost(self):
        boosted: set[int] = set()
        for nexus in self.townhalls.ready:
            if nexus.energy < 50:
                continue
            candidates = []
            # Tech & Upgrades first, then Robo, then Workers, then Gates
            for unit_type in (
                UnitTypeId.FORGE,
                UnitTypeId.TWILIGHTCOUNCIL,
                UnitTypeId.CYBERNETICSCORE,
                UnitTypeId.ROBOTICSFACILITY,
            ):
                candidates += self.structures(unit_type).ready
            if self.supply_workers < MAX_WORKERS:
                candidates += self.townhalls.ready
            candidates += self.structures(UnitTypeId.GATEWAY).ready
            for target in candidates:
                if target.tag in boosted or target.is_idle or target.has_buff(BuffId.CHRONOBOOSTENERGYCOST):
                    continue
                nexus(AbilityId.EFFECT_CHRONOBOOSTENERGYCOST, target)
                boosted.add(target.tag)
                break

    def handle_battery_overcharge(self):
        threats = self.threats()
        if not threats:
            return
        for battery in self.structures(UnitTypeId.SHIELDBATTERY).ready:
            if threats.closer_than(15, battery):
                for nexus in self.townhalls.ready:
                    if nexus.energy >= 50 and not battery.has_buff(BuffId.CHRONOBOOSTENERGYCOST):
                        nexus(AbilityId.BATTERYOVERCHARGE_BATTERYOVERCHARGE, battery)
                        return

    def build_workers(self):
        for nexus in self.townhalls.ready.idle:
            target_workers = min(MAX_WORKERS, max(16, self.townhalls.ready.amount * 22))
            if self.supply_workers + self.already_pending(UnitTypeId.PROBE) < target_workers and self.can_afford(UnitTypeId.PROBE):
                nexus.train(UnitTypeId.PROBE)

    async def build_pylons(self):
        if not self.townhalls.ready or self.supply_cap >= 200:
            return
        big = self.gate_count() >= 4 or self.supply_used > 80
        if self.supply_left >= (12 if big else 6) or self.already_pending(UnitTypeId.PYLON) >= (2 if big else 1):
            return
        if self.can_afford(UnitTypeId.PYLON):
            base = self.townhalls.ready.random
            await self.build(UnitTypeId.PYLON, near=base.position.towards(self.game_info.map_center, 6), placement_step=4)

    async def expand(self):
        active_bases = self.townhalls.amount
        if active_bases >= MAX_BASES:
            return
        need_expand = (
            active_bases == 1 and (self.supply_workers >= 18 or self.minerals >= 400)
        ) or (
            active_bases == 2 and (self.supply_workers >= 38 or self.minerals >= 500)
        )
        if need_expand and self.can_afford(UnitTypeId.NEXUS) and not self.already_pending(UnitTypeId.NEXUS):
            await self.expand_now()

    def build_assimilators(self):
        if not self.gate_count():
            return
        for nexus in self.townhalls.ready:
            for geyser in self.vespene_geyser.closer_than(10, nexus):
                if not self.can_afford(UnitTypeId.ASSIMILATOR) or self.already_pending(UnitTypeId.ASSIMILATOR) >= 2:
                    return
                if self.gas_buildings.closer_than(1, geyser):
                    continue
                worker = self.select_build_worker(geyser.position)
                if worker:
                    worker.build_gas(geyser)
                    worker.gather(self.mineral_field.closest_to(nexus), queue=True)
                    return

    # ---------------- Tech and production ----------------

    def gate_count(self) -> int:
        return self.structures({UnitTypeId.GATEWAY, UnitTypeId.WARPGATE}).amount

    async def build_near_pylon(self, unit_type: UnitTypeId):
        pylons = self.structures(UnitTypeId.PYLON).ready
        if pylons and self.townhalls and self.can_afford(unit_type):
            pylon = pylons.closest_to(self.start_location)
            await self.build(unit_type, near=pylon.position.towards(self.game_info.map_center, 3))

    async def build_production_and_tech(self):
        cores = self.structures(UnitTypeId.CYBERNETICSCORE)
        twilights = self.structures(UnitTypeId.TWILIGHTCOUNCIL)
        forges = self.structures(UnitTypeId.FORGE)
        robos = self.structures(UnitTypeId.ROBOTICSFACILITY)

        if not self.gate_count() and not self.already_pending(UnitTypeId.GATEWAY):
            await self.build_near_pylon(UnitTypeId.GATEWAY)
        elif not cores:
            if self.structures(UnitTypeId.GATEWAY).ready and not self.already_pending(UnitTypeId.CYBERNETICSCORE):
                await self.build_near_pylon(UnitTypeId.CYBERNETICSCORE)
        elif cores.ready:
            # Build Robotics Facility and Twilight Council
            for tech in (UnitTypeId.ROBOTICSFACILITY, UnitTypeId.TWILIGHTCOUNCIL):
                if not self.structures(tech) and not self.already_pending(tech):
                    await self.build_near_pylon(tech)

            # Defensive Shield Battery at natural / main
            if not self.structures(UnitTypeId.SHIELDBATTERY) and not self.already_pending(UnitTypeId.SHIELDBATTERY):
                if self.townhalls.amount >= 2 or self.time > 180:
                    base = self.townhalls.closest_to(self.game_info.map_center)
                    pylons = self.structures(UnitTypeId.PYLON).ready.closer_than(10, base)
                    if pylons and self.can_afford(UnitTypeId.SHIELDBATTERY):
                        await self.build(UnitTypeId.SHIELDBATTERY, near=pylons.first.position)

            # Forge for Ground Weapons / Armor upgrades
            if twilights.ready or robos.ready:
                if not forges and not self.already_pending(UnitTypeId.FORGE):
                    await self.build_near_pylon(UnitTypeId.FORGE)

            # Scale Gateways up to MAX_GATES
            target_gates = min(MAX_GATES, max(4, self.townhalls.ready.amount * 3))
            if twilights and self.gate_count() < target_gates and self.already_pending(UnitTypeId.GATEWAY) < 2:
                await self.build_near_pylon(UnitTypeId.GATEWAY)

        # Tech Research
        if cores.ready.idle and not self.already_pending_upgrade(UpgradeId.WARPGATERESEARCH):
            if self.can_afford(UpgradeId.WARPGATERESEARCH):
                self.research(UpgradeId.WARPGATERESEARCH)

        if twilights.ready.idle:
            if not self.already_pending_upgrade(UpgradeId.BLINKTECH) and UpgradeId.BLINKTECH not in self.state.upgrades:
                if self.can_afford(UpgradeId.BLINKTECH):
                    self.research(UpgradeId.BLINKTECH)
            elif not self.already_pending_upgrade(UpgradeId.CHARGE) and UpgradeId.CHARGE not in self.state.upgrades:
                if self.can_afford(UpgradeId.CHARGE):
                    self.research(UpgradeId.CHARGE)

        if forges.ready.idle:
            if not self.already_pending_upgrade(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1) and UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1 not in self.state.upgrades:
                if self.can_afford(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1):
                    self.research(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1)
            elif twilights.ready and not self.already_pending_upgrade(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2) and UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2 not in self.state.upgrades:
                if self.can_afford(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2):
                    self.research(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL2)
            elif not self.already_pending_upgrade(UpgradeId.PROTOSSGROUNDARMORSLEVEL1) and UpgradeId.PROTOSSGROUNDARMORSLEVEL1 not in self.state.upgrades:
                if self.can_afford(UpgradeId.PROTOSSGROUNDARMORSLEVEL1):
                    self.research(UpgradeId.PROTOSSGROUNDARMORSLEVEL1)

    async def train_army(self):
        robos = self.structures(UnitTypeId.ROBOTICSFACILITY).ready.idle
        observers = self.units(UnitTypeId.OBSERVER)
        prisms = self.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING})

        # Robo Production Order: 1 Observer -> 1 Warp Prism -> Immortals
        if robos:
            if not observers and not self.already_pending(UnitTypeId.OBSERVER):
                if self.can_afford(UnitTypeId.OBSERVER):
                    robos.first.train(UnitTypeId.OBSERVER)
            elif not prisms and not self.already_pending(UnitTypeId.WARPPRISM):
                if self.can_afford(UnitTypeId.WARPPRISM):
                    robos.first.train(UnitTypeId.WARPPRISM)
            elif self.can_afford(UnitTypeId.IMMORTAL):
                robos.first.train(UnitTypeId.IMMORTAL)

        if not self.structures(UnitTypeId.CYBERNETICSCORE).ready:
            return

        warpgate_done = UpgradeId.WARPGATERESEARCH in self.state.upgrades
        for gateway in self.structures(UnitTypeId.GATEWAY).ready.idle:
            if warpgate_done:
                gateway(AbilityId.MORPH_WARPGATE)
            elif self.can_afford(UnitTypeId.STALKER):
                gateway.train(UnitTypeId.STALKER)

        warpgates = self.structures(UnitTypeId.WARPGATE).ready
        pylons = self.structures(UnitTypeId.PYLON).ready
        phasing_prisms = self.units(UnitTypeId.WARPPRISMPHASING)
        if not warpgates or (not pylons and not phasing_prisms):
            return

        # Prefer forward Phasing Warp Prism if available, otherwise forward safe Pylon
        if phasing_prisms:
            power_source = phasing_prisms.first
        else:
            safe = pylons.filter(lambda p: not self.enemy_units.closer_than(12, p))
            power_source = (safe or pylons).closest_to(self.enemy_start_locations[0])

        for warpgate in warpgates:
            abilities = await self.get_available_abilities(warpgate)
            # Warp in Stalker if gas available; otherwise Zealot as mineral dump
            can_stalker = AbilityId.WARPGATETRAIN_STALKER in abilities and self.can_afford(UnitTypeId.STALKER)
            can_zealot = AbilityId.WARPGATETRAIN_ZEALOT in abilities and self.can_afford(UnitTypeId.ZEALOT)

            unit_to_warp = None
            ability = None
            if can_stalker and self.vespene >= 50:
                unit_to_warp = UnitTypeId.STALKER
                ability = AbilityId.WARPGATETRAIN_STALKER
            elif can_zealot and (self.minerals > 250 or self.vespene < 50):
                unit_to_warp = UnitTypeId.ZEALOT
                ability = AbilityId.WARPGATETRAIN_ZEALOT

            if not unit_to_warp or not ability:
                continue

            position = power_source.position.random_on_distance(4)
            placement = await self.find_placement(ability, position, placement_step=1)
            if placement:
                warpgate.warp_in(unit_to_warp, placement)

    # ---------------- Micro ----------------

    def retreat_point(self, unit: Unit, enemies: Units, step: float = 4) -> Point2:
        x, y = 0.0, 0.0
        for enemy in enemies:
            distance = unit.distance_to(enemy)
            if 0.01 < distance < 12:
                x += (unit.position.x - enemy.position.x) / distance**3
                y += (unit.position.y - enemy.position.y) / distance**3
        length = (x * x + y * y) ** 0.5
        if length == 0:
            return unit.position.towards(self.start_location, step)
        point = Point2((unit.position.x + x / length * step, unit.position.y + y / length * step))
        if not unit.is_flying and not self.can_path(point):
            return unit.position.towards(self.start_location, step)
        return point

    def can_path(self, point: Point2) -> bool:
        area = self.game_info.playable_area
        inside = area.x <= point.x < area.x + area.width and area.y <= point.y < area.y + area.height
        return inside and self.in_pathing_grid(point)

    def threats(self) -> Units:
        army = self.enemy_units.filter(lambda e: e.can_attack or e.type_id in {UnitTypeId.WIDOWMINE, UnitTypeId.LURKERMP, UnitTypeId.DARKTEMPLAR})
        defences = self.enemy_structures.filter(
            lambda e: e.is_ready and (e.can_attack or e.type_id == UnitTypeId.BUNKER)
        )
        return army + defences

    def micro_observer(self):
        observers = self.units(UnitTypeId.OBSERVER)
        if not observers:
            return
        stalkers = self.units(UnitTypeId.STALKER)
        threats = self.threats()
        danger = threats.filter(lambda e: e.can_attack_air)

        for obs in observers:
            if danger and danger.closest_distance_to(obs) < 8:
                obs.move(self.retreat_point(obs, danger, step=6))
            elif stalkers:
                # Hover slightly ahead of stalkers for high-ground vision and detection
                lead_target = stalkers.center.towards(self.enemy_start_locations[0], 5)
                if obs.distance_to(lead_target) > 2:
                    obs.move(lead_target)
            elif self.enemy_start_locations:
                obs.move(self.enemy_start_locations[0])

    def micro_warp_prism(self):
        prisms = self.units({UnitTypeId.WARPPRISM, UnitTypeId.WARPPRISMPHASING})
        if not prisms:
            return
        prism = prisms.first
        threats = self.threats()
        danger = threats.filter(lambda e: e.can_attack_air)
        stalkers = self.units(UnitTypeId.STALKER)

        # 1. Unload cargo if safe
        if prism.type_id == UnitTypeId.WARPPRISM and prism.cargo_used > 0:
            clear = not threats or threats.closest_distance_to(prism) > 6
            if clear and self.can_path(prism.position):
                prism(AbilityId.UNLOADALLAT_WARPPRISM, prism)
            else:
                prism.move(self.retreat_point(prism, threats))
            return

        # 2. Avoid anti-air danger
        if danger and danger.closest_distance_to(prism) < 8:
            if prism.type_id == UnitTypeId.WARPPRISMPHASING:
                prism(AbilityId.MORPH_WARPPRISMTRANSPORTMODE)
            else:
                prism.move(self.retreat_point(prism, danger))
            return

        # 3. Rescue dying Stalkers
        if threats and prism.type_id == UnitTypeId.WARPPRISM:
            dying = stalkers.filter(
                lambda s: s.shield_percentage < 0.2
                and s.distance_to(prism) < 6
                and threats.closest_distance_to(s) < 9
            )
            if dying:
                prism(AbilityId.SMART, min(dying, key=lambda s: s.health + s.shield))
                return

        # 4. Phasing mode for forward warp-ins during attack
        if self.attacking and stalkers and not danger:
            target_spot = stalkers.center.towards(self.enemy_start_locations[0], 2)
            if prism.type_id == UnitTypeId.WARPPRISM:
                if prism.distance_to(target_spot) < 3:
                    prism(AbilityId.MORPH_WARPPRISMPHASINGMODE)
                else:
                    prism.move(target_spot)
            return

        # 5. Follow army in transport mode
        if prism.type_id == UnitTypeId.WARPPRISMPHASING and not self.attacking:
            prism(AbilityId.MORPH_WARPPRISMTRANSPORTMODE)
        elif prism.type_id == UnitTypeId.WARPPRISM and stalkers:
            safe_spot = stalkers.center.towards(self.start_location, 4.5)
            if prism.distance_to(safe_spot) > 2:
                prism.move(safe_spot)

    def micro_immortals(self):
        immortals = self.units(UnitTypeId.IMMORTAL)
        if not immortals:
            return
        enemies = (self.enemy_units + self.enemy_structures).filter(
            lambda e: e.type_id not in IGNORED and not e.is_flying and (not e.is_cloaked or e.is_revealed)
        )
        stalkers = self.units(UnitTypeId.STALKER)
        guard = stalkers.center if stalkers else self.start_location

        for immortal in immortals:
            in_range = enemies.filter(lambda e: e.is_visible).in_attack_range_of(immortal)
            if immortal.weapon_cooldown == 0 and in_range:
                # Prioritize armored targets (tanks, roaches, marauders, buildings)
                target = min(in_range, key=lambda e: (not e.is_armored, e.health + e.shield))
                immortal.attack(target)
            elif self.attacking and enemies:
                immortal.attack(enemies.closest_to(immortal))
            elif immortal.distance_to(guard) > 6:
                immortal.move(guard)

    def micro_zealots(self):
        zealots = self.units(UnitTypeId.ZEALOT)
        if not zealots:
            return
        enemies = (self.enemy_units + self.enemy_structures).filter(
            lambda e: e.type_id not in IGNORED and not e.is_flying and (not e.is_cloaked or e.is_revealed)
        )
        stalkers = self.units(UnitTypeId.STALKER)
        front = stalkers.center.towards(self.enemy_start_locations[0], 4) if stalkers else self.start_location

        for zealot in zealots:
            if enemies and (self.attacking or enemies.closer_than(15, zealot)):
                zealot.attack(enemies.closest_to(zealot))
            elif zealot.distance_to(front) > 4:
                zealot.attack(front)

    def update_attack_state(self, stalkers: Units):
        army_supply = self.supply_army
        threats = self.threats()

        # Dynamic combat strength check
        if army_supply >= ATTACK_SUPPLY:
            self.attacking = True
        elif army_supply <= RETREAT_SUPPLY:
            self.attacking = False
        elif threats:
            # Check local power ratio
            our_health = sum(u.health + u.shield for u in self.units({UnitTypeId.STALKER, UnitTypeId.IMMORTAL, UnitTypeId.ZEALOT}))
            threat_health = sum(e.health + e.shield for e in threats)
            if our_health > threat_health * 1.3:
                self.attacking = True
            elif our_health < threat_health * 0.7:
                self.attacking = False

    def next_search_point(self, unit: Unit) -> Point2:
        if not self.search_points:
            enemy_main = self.enemy_start_locations[0]
            self.search_points = [enemy_main] + sorted(
                self.expansion_locations_list, key=lambda p: p.distance_to(enemy_main)
            )
        if unit.distance_to(self.search_points[0]) < 6:
            self.search_points.pop(0)
            return self.next_search_point(unit)
        return self.search_points[0]

    async def micro_stalkers(self):
        stalkers = self.units(UnitTypeId.STALKER)
        if not stalkers:
            return
        self.update_attack_state(stalkers)

        enemies = (self.enemy_units + self.enemy_structures).filter(
            lambda e: e.type_id not in IGNORED and (not e.is_cloaked or e.is_revealed)
        )
        threats = self.threats()
        defending = any(threats.closer_than(25, base) for base in self.townhalls)

        has_blink = UpgradeId.BLINKTECH in self.state.upgrades
        abilities_by_tag: dict[int, list[AbilityId]] = {}
        if has_blink:
            for stalker, abils in zip(stalkers, await self.get_available_abilities(stalkers)):
                abilities_by_tag[stalker.tag] = abils

        home = self.townhalls.closest_to(self.enemy_start_locations[0]) if self.townhalls else None
        guard = home.position.towards(self.game_info.map_center, 8) if home else self.start_location

        for stalker in stalkers:
            abils = abilities_by_tag.get(stalker.tag, [])
            can_blink = AbilityId.EFFECT_BLINK_STALKER in abils

            # 1. Defensive Blink when low shields
            if can_blink and stalker.shield_percentage < 0.3 and threats.closer_than(10, stalker):
                stalker(AbilityId.EFFECT_BLINK_STALKER, self.retreat_point(stalker, threats, step=8))
                continue

            # 2. Offensive Blink snipe on high-priority / fleeing low health targets
            if can_blink and stalker.shield_percentage > 0.7 and self.attacking:
                prime_targets = enemies.filter(
                    lambda e: (
                        e.type_id in {UnitTypeId.SIEGETANKSIEGED, UnitTypeId.COLOSSUS, UnitTypeId.BANSHEE, UnitTypeId.MEDIVAC, UnitTypeId.DISRUPTOR}
                        or (e.is_armored and e.health_percentage < 0.4)
                    )
                    and 6 < stalker.distance_to(e) < 10
                )
                if prime_targets:
                    snipe = prime_targets.closest_to(stalker)
                    stalker(AbilityId.EFFECT_BLINK_STALKER, stalker.position.towards(snipe.position, 7))
                    continue

            in_range = enemies.filter(lambda e: e.is_visible).in_attack_range_of(stalker)

            if stalker.weapon_cooldown == 0 and in_range:
                self.focus_fire(stalker, in_range)
                continue

            # Kite only what we out-range or match
            close = threats.filter(
                lambda e: stalker.distance_to(e) < 6 and e.ground_range <= stalker.ground_range
            )
            if stalker.weapon_cooldown > 0 and close:
                stalker.move(self.retreat_point(stalker, close, step=3))
            elif not (self.attacking or defending):
                if stalker.distance_to(guard) > 6:
                    stalker.move(guard)
            elif enemies:
                target = enemies.closest_to(stalker)
                stalker.attack(target.position)
            else:
                stalker.attack(self.next_search_point(stalker))

    def focus_fire(self, stalker: Unit, in_range: Units):
        """Shoot the most urgent, weakest target that isn't already dead this step."""
        def damage(enemy: Unit) -> float:
            return max((18 if enemy.is_armored else 13) - enemy.armor, 1)

        alive = in_range.filter(lambda e: e.health + e.shield > self.damage_queued.get(e.tag, 0))
        target = min(
            alive or in_range,
            key=lambda e: (
                not (e.can_attack or e.type_id == UnitTypeId.BUNKER),  # fighters before buildings/eggs
                e.type_id in {UnitTypeId.SCV, UnitTypeId.PROBE, UnitTypeId.DRONE},
                e.health + e.shield,
            ),
            )
        stalker.attack(target)
        self.damage_queued[target.tag] = self.damage_queued.get(target.tag, 0) + damage(target)


if __name__ == "__main__":
    run_game(
        maps.get("HonorgroundsLE"),
        [
            Bot(Race.Protoss, AlphaStarWannabe()),
            Computer(Race.Terran, Difficulty.VeryHard),
        ],
        realtime=False,  # set to False to test much faster than real time
    )