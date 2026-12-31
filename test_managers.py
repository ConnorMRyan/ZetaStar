from __future__ import annotations

import unittest
import zlib
from unittest.mock import MagicMock, AsyncMock, patch
from types import SimpleNamespace

from sc2.bot_ai import BotAI
from sc2.data import Difficulty, Race
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.ids.ability_id import AbilityId
from sc2.ids.effect_id import EffectId
from sc2.position import Point2
from sc2.unit import UnitOrder

from bot.common import install_safe_unit_order_patch
from replay_analyzer import summarize_replays
from bot.alphastar_wannabe import AlphaStarWannabe
from bot.economy_manager import EconomyManager
from bot.production_manager import ProductionManager
from bot.scout_manager import ScoutManager
from bot.strategy_manager import StrategyManager
from bot.army_director import ArmyDirector
from bot.ladder_tester import run_ladder_regression_matrix


class TestBotManagers(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.bot = MagicMock()
        self.bot.time = 200.0
        self.bot.minerals = 1000
        self.bot.vespene = 500
        self.bot.supply_workers = 30
        self.bot.supply_army = 30
        self.bot.supply_left = 20
        self.bot.supply_cap = 200
        self.bot.enemy_race = Race.Terran
        self.bot.start_location = Point2((20, 20))
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = [Point2((30, 30)), Point2((60, 60)), Point2((100, 100))]
        self.bot.army_director = SimpleNamespace(get_defense_threats=lambda: [])
        self.bot.state.upgrades = set()
        threats_mock = MagicMock()
        threats_mock.closer_than.return_value = []
        threats_mock.__iter__.return_value = []
        threats_mock.__len__.return_value = 0
        threats_mock.__bool__.return_value = False
        self.bot.threats.return_value = threats_mock
        self.bot.calculate_supply_cost.side_effect = lambda t: 2 if t == UnitTypeId.STALKER else 4

    async def test_economy_manager_oversaturation_and_capacity(self):
        econ = EconomyManager(self.bot)
        th1 = MagicMock()
        th1.ideal_harvesters = 16
        th1.assigned_harvesters = 14
        th1.is_idle = True
        self.bot.townhalls.ready = [th1]
        self.bot.mineral_field.closer_than.return_value = [MagicMock()]
        self.bot.gas_buildings.ready = []
        self.bot.already_pending.return_value = 1  # 1 Nexus under construction

        capacity = econ.calculate_ideal_worker_capacity()
        # 16 ideal + (8 * 1 pending) = 24
        self.assertEqual(capacity, 24)

    async def test_production_manager_warp_gate_no_overwrite(self):
        prod = ProductionManager(self.bot)
        self.bot.strategy_manager = StrategyManager(self.bot)
        gate = MagicMock()
        gate.is_idle = True

        def structures_mock(unit_type):
            mock_res = MagicMock()
            if unit_type == UnitTypeId.GATEWAY:
                mock_res.ready.idle = [gate]
            else:
                mock_res.ready.idle = []
                mock_res.ready = MagicMock()
                mock_res.ready.__len__.return_value = 0
                mock_res.ready.__bool__.return_value = False
            return mock_res

        self.bot.structures = structures_mock
        self.bot.units.return_value = []
        self.bot.already_pending.return_value = 0
        self.bot.state.upgrades.add(UpgradeId.WARPGATERESEARCH)

        # Ensure train_and_warp_army does not issue train orders to standard gateways when Warp Gate is researched
        await prod.train_and_warp_army()
        gate.train.assert_not_called()

    async def test_strategy_manager_threat_evaluation(self):
        strat = StrategyManager(self.bot)
        self.bot.scout_manager = ScoutManager(self.bot)
        self.bot.enemy_units = []

        # Single Starport should not trigger heavy air
        self.bot.scout_manager.seen_enemy_structures[123] = (UnitTypeId.STARPORT, Point2((120, 120)), 150.0)
        strat.evaluate_threats()
        self.assertFalse(strat.threat_heavy_air)

        # 2+ air combat units should trigger heavy air
        self.bot.scout_manager.seen_enemy_units[1] = (UnitTypeId.BANSHEE, Point2((100, 100)), 190.0)
        self.bot.scout_manager.seen_enemy_units[2] = (UnitTypeId.BANSHEE, Point2((100, 100)), 190.0)
        strat.evaluate_threats()
        self.assertTrue(strat.threat_heavy_air)

    async def test_observed_terran_composition_overrides_production_structure_guess(self):
        strat = StrategyManager(self.bot)
        scout = ScoutManager(self.bot)
        self.bot.scout_manager = scout
        self.bot.enemy_units = []
        self.bot.townhalls.ready.amount = 3
        scout.seen_enemy_structures = {
            1: (UnitTypeId.BARRACKS, Point2((100, 100)), 190.0),
            2: (UnitTypeId.FACTORY, Point2((102, 100)), 190.0),
        }
        scout.seen_enemy_units = {
            3: (UnitTypeId.MARINE, Point2((100, 100)), 190.0),
            4: (UnitTypeId.MARINE, Point2((101, 100)), 190.0),
            5: (UnitTypeId.SIEGETANK, Point2((102, 100)), 190.0),
        }

        strat.evaluate_threats()
        strat.update_target_composition()

        self.assertTrue(strat.threat_bio)
        self.assertFalse(strat.threat_mech_armored)
        self.assertGreater(strat.target_colossi, 0)

        scout.seen_enemy_units = {
            3: (UnitTypeId.MARINE, Point2((100, 100)), 190.0),
            5: (UnitTypeId.SIEGETANK, Point2((102, 100)), 190.0),
            6: (UnitTypeId.SIEGETANKSIEGED, Point2((103, 100)), 190.0),
            7: (UnitTypeId.THOR, Point2((104, 100)), 190.0),
        }

        strat.evaluate_threats()
        strat.update_target_composition()

        self.assertFalse(strat.threat_bio)
        self.assertTrue(strat.threat_mech_armored)
        self.assertEqual(strat.target_colossi, 0)
        self.assertEqual(strat.target_immortals, 4)

    async def test_lurker_counter_composition_precedes_generic_heavy_air(self):
        strat = StrategyManager(self.bot)
        self.bot.enemy_race = Race.Zerg
        self.bot.townhalls.ready.amount = 3
        self.bot.time = 500.0
        strat.threat_lurkers = True
        strat.threat_heavy_air = True

        strat.update_target_composition()

        self.assertEqual(strat.target_immortals, 5)
        self.assertEqual(strat.desired_observers, 2)

    async def test_observer_target_keeps_recon_after_opening(self):
        strat = StrategyManager(self.bot)
        self.bot.time = 500.0
        self.bot.townhalls.ready.amount = 3

        strat.update_target_composition()

        self.assertEqual(strat.desired_observers, 2)

    async def test_air_tech_is_not_built_without_unmet_air_unit_targets(self):
        prod = ProductionManager(self.bot)
        pylon = MagicMock(position=Point2((25, 25)))
        core = MagicMock(is_powered=True)
        self.bot.townhalls.ready.amount = 4
        self.bot.townhalls.ready.__bool__.return_value = True
        self.bot.structures = lambda unit_type: self._production_structures(
            unit_type,
            pylon=pylon,
            core=core,
        )
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.build = AsyncMock(return_value=True)
        self.bot.strategy_manager = SimpleNamespace(
            early_shield_battery=False,
            threat_heavy_air=False,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_colossi=0,
            target_high_templars=0,
            target_archons=0,
            threat_bio=False,
            delay_third_base=False,
            prioritize_gateways=False,
        )

        await prod.build_tech_and_production()

        air_builds = [call.args[0] for call in self.bot.build.await_args_list]
        self.assertNotIn(UnitTypeId.STARGATE, air_builds)
        self.assertNotIn(UnitTypeId.FLEETBEACON, air_builds)

    async def test_air_unit_target_builds_matching_stargate_tech(self):
        prod = ProductionManager(self.bot)
        pylon = MagicMock(position=Point2((25, 25)))
        core = MagicMock(is_powered=True)
        self.bot.townhalls.ready.amount = 3
        self.bot.townhalls.ready.__bool__.return_value = True
        self.bot.structures = lambda unit_type: self._production_structures(
            unit_type,
            pylon=pylon,
            core=core,
        )
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.build = AsyncMock(return_value=True)
        self.bot.strategy_manager = SimpleNamespace(
            early_shield_battery=False,
            threat_heavy_air=False,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=2,
            target_colossi=0,
            target_high_templars=0,
            target_archons=0,
            threat_bio=False,
            delay_third_base=False,
            prioritize_gateways=False,
        )

        await prod.build_tech_and_production()

        air_builds = [call.args[0] for call in self.bot.build.await_args_list]
        self.assertIn(UnitTypeId.STARGATE, air_builds)
        self.assertNotIn(UnitTypeId.FLEETBEACON, air_builds)

    async def test_fulfilled_air_quota_does_not_build_another_stargate(self):
        prod = ProductionManager(self.bot)
        pylon = MagicMock(position=Point2((25, 25)))
        core = MagicMock(is_powered=True)
        self.bot.townhalls.ready.amount = 4
        self.bot.townhalls.ready.__bool__.return_value = True
        self.bot.structures = lambda unit_type: self._production_structures(
            unit_type,
            pylon=pylon,
            core=core,
        )
        self.bot.units.side_effect = lambda unit_type: (
            [MagicMock(), MagicMock()] if unit_type == UnitTypeId.VOIDRAY else []
        )
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.build = AsyncMock(return_value=True)
        self.bot.strategy_manager = SimpleNamespace(
            early_shield_battery=False,
            threat_heavy_air=False,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=2,
            target_colossi=0,
            target_high_templars=0,
            target_archons=0,
            threat_bio=False,
            delay_third_base=False,
            prioritize_gateways=False,
        )

        await prod.build_tech_and_production()

        air_builds = [call.args[0] for call in self.bot.build.await_args_list]
        self.assertNotIn(UnitTypeId.STARGATE, air_builds)

    async def test_tempest_target_builds_fleet_beacon_after_stargate(self):
        prod = ProductionManager(self.bot)
        pylon = MagicMock(position=Point2((25, 25)))
        core = MagicMock(is_powered=True)
        stargate = self._production_structures(
            UnitTypeId.STARGATE,
            pylon=pylon,
            core=core,
        )
        stargate.amount = 1
        stargate.ready.amount = 1
        stargate.ready.__bool__.return_value = True
        stargate.__bool__.return_value = True
        self.bot.townhalls.ready.amount = 3
        self.bot.townhalls.ready.__bool__.return_value = True
        self.bot.structures = lambda unit_type: (
            stargate
            if unit_type == UnitTypeId.STARGATE
            else self._production_structures(unit_type, pylon=pylon, core=core)
        )
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.build = AsyncMock(return_value=True)
        self.bot.strategy_manager = SimpleNamespace(
            early_shield_battery=False,
            threat_heavy_air=False,
            target_tempests=2,
            target_carriers=0,
            target_voidrays=0,
            target_colossi=0,
            target_high_templars=0,
            target_archons=0,
            threat_bio=False,
            delay_third_base=False,
            prioritize_gateways=False,
        )
        self.bot.calculate_cost.side_effect = lambda unit_type: (
            SimpleNamespace(minerals=300, vespene=200)
            if unit_type == UnitTypeId.FLEETBEACON
            else SimpleNamespace(minerals=100, vespene=100)
        )

        await prod.build_tech_and_production()

        air_builds = [call.args[0] for call in self.bot.build.await_args_list]
        self.assertIn(UnitTypeId.FLEETBEACON, air_builds)
        self.assertNotIn(UnitTypeId.STARGATE, air_builds)

    async def test_air_resource_reserve_only_applies_after_core_and_prerequisite(self):
        prod = ProductionManager(self.bot)
        stargate = MagicMock(is_powered=True)
        stargate_collection = MagicMock()
        stargate_collection.amount = 1
        stargate_collection.ready = MagicMock()
        stargate_collection.ready.idle = [stargate]
        stargate_collection.ready.__bool__.return_value = True

        def structures(unit_type):
            result = MagicMock()
            if unit_type == UnitTypeId.STARGATE:
                return stargate_collection
            result.amount = 0
            result.ready = MagicMock()
            result.ready.__bool__.return_value = False
            result.__bool__.return_value = False
            return result

        self.bot.structures = structures
        self.bot.townhalls.ready.amount = 3
        self.bot.supply_army = 50
        self.bot.minerals = 400
        self.bot.vespene = 240
        self.bot.already_pending.return_value = 0
        self.bot.strategy_manager = SimpleNamespace(target_tempests=1, target_carriers=0, target_voidrays=0)
        self.bot.units.return_value = []
        self.bot.calculate_cost.side_effect = lambda unit_type: {
            UnitTypeId.FLEETBEACON: SimpleNamespace(minerals=300, vespene=200),
            UnitTypeId.TEMPEST: SimpleNamespace(minerals=250, vespene=175),
            UnitTypeId.STALKER: SimpleNamespace(minerals=125, vespene=50),
        }[unit_type]
        self.bot.can_afford.return_value = True

        self.assertEqual(prod.get_air_resource_reserve(), (300, 200))
        self.assertFalse(prod.can_afford_preserving_air(UnitTypeId.STALKER))

        fleet_beacon = MagicMock()
        fleet_beacon.ready = MagicMock()
        fleet_beacon.ready.__bool__.return_value = True
        self.bot.structures = lambda unit_type: (
            stargate_collection if unit_type == UnitTypeId.STARGATE else fleet_beacon
        )
        self.assertEqual(prod.get_air_resource_reserve(), (250, 175))

        self.bot.supply_army = 20
        self.assertEqual(prod.get_air_resource_reserve(), (0, 0))
        self.assertTrue(prod.can_afford_preserving_air(UnitTypeId.STALKER))

    async def test_archon_templars_can_be_warped_before_storm_research(self):
        prod = ProductionManager(self.bot)
        gate = MagicMock(is_powered=True)
        self.bot.strategy_manager = SimpleNamespace(
            desired_observers=0,
            target_colossi=0,
            target_immortals=0,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=1,
            target_stalkers=0,
            max_zealot_share=0.15,
            threat_heavy_air=False,
        )
        self.bot.units.return_value = []
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.supply_left = 20
        self.bot.vespene = 500
        self.bot.townhalls.ready.amount = 1
        self.bot.state.upgrades.clear()

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type in {
                UnitTypeId.TEMPLARARCHIVE,
                UnitTypeId.WARPGATE,
            }
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_HIGHTEMPLAR}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        await prod.train_and_warp_army()

        gate.warp_in.assert_called_once_with(UnitTypeId.HIGHTEMPLAR, Point2((40, 40)))

    async def test_robotics_facility_prioritizes_combat_when_army_is_below_floor(self):
        prod = ProductionManager(self.bot)
        robo = MagicMock(is_powered=True)
        self.bot.strategy_manager = SimpleNamespace(
            desired_observers=2,
            target_colossi=0,
            target_immortals=2,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=0,
            target_stalkers=10,
            max_zealot_share=0.35,
            threat_heavy_air=False,
        )
        self.bot.supply_army = 0
        self.bot.supply_left = 20
        self.bot.vespene = 500
        self.bot.units.return_value = []
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = [robo] if unit_type == UnitTypeId.ROBOTICSFACILITY else []
            result.ready.__bool__.return_value = unit_type == UnitTypeId.ROBOTICSFACILITY
            result.ready.filter.return_value = []
            return result

        self.bot.structures.side_effect = structures

        await prod.train_and_warp_army()

        robo.train.assert_called_once_with(UnitTypeId.IMMORTAL)

    async def test_nexus_reserve_applies_to_army_without_urgent_need(self):
        bot = AlphaStarWannabe()
        bot.economy_manager = EconomyManager(bot)
        bot.economy_manager.saving_for_nexus = True
        bot.strategy_manager.timing_attack_supply = 140
        bot.army_director = SimpleNamespace(get_defense_threats=lambda: [])
        bot.supply_army = 0
        bot.saving_for_nexus_stall_count = 0
        bot.minerals = 500
        bot.calculate_cost = MagicMock(return_value=SimpleNamespace(minerals=125))

        with patch.object(BotAI, "can_afford", return_value=True):
            can_afford = bot.can_afford(UnitTypeId.STALKER)

        self.assertFalse(can_afford)

    async def test_urgent_military_need_requires_defense_or_severe_stall_debt(self):
        econ = EconomyManager(self.bot)
        self.bot.strategy_manager = SimpleNamespace(timing_attack_supply=140)
        self.bot.supply_army = 0
        self.bot.saving_for_nexus_stall_count = 0
        self.bot.saving_for_nexus_total_stall_time = 0.0
        self.assertFalse(econ.has_urgent_military_need())

        self.bot.army_director.get_defense_threats = lambda: [MagicMock()]
        self.assertTrue(econ.has_urgent_military_need())

        self.bot.army_director.get_defense_threats = lambda: []
        self.bot.time = 100.0
        econ.record_nexus_saving_stall(25.0)
        self.assertFalse(econ.has_urgent_military_need())
        self.bot.time = 125.0
        econ.record_nexus_saving_stall(25.0)
        self.assertTrue(econ.has_urgent_military_need())
        self.bot.time = 185.0
        self.assertFalse(econ.has_urgent_military_need())

    async def test_battery_recharge_requires_available_ability_and_reserved_energy(self):
        prod = ProductionManager(self.bot)
        nexus = MagicMock(tag=11, energy=75)
        battery = MagicMock()
        threat = MagicMock()
        threats = MagicMock()
        threats.__bool__.return_value = True
        threats.closer_than.return_value = [threat]
        self.bot.threats.return_value = threats
        self.bot.townhalls.ready = [nexus]
        self.bot.structures.return_value.ready = [battery]
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.ENERGYRECHARGE_ENERGYRECHARGE]])

        await prod.handle_battery_overcharge()

        nexus.assert_not_called()
        self.bot.get_available_abilities.assert_not_awaited()

        nexus.energy = 100
        self.bot.get_available_abilities.return_value = [[]]
        await prod.handle_battery_overcharge()
        nexus.assert_not_called()

        self.bot.get_available_abilities.return_value = [[AbilityId.ENERGYRECHARGE_ENERGYRECHARGE]]
        await prod.handle_battery_overcharge()
        nexus.assert_called_once_with(AbilityId.ENERGYRECHARGE_ENERGYRECHARGE)

    async def test_battery_recharge_skips_nexus_reserved_for_chrono(self):
        prod = ProductionManager(self.bot)
        nexus = MagicMock(tag=12, energy=100)
        battery = MagicMock()
        threat = MagicMock()
        threats = MagicMock()
        threats.__bool__.return_value = True
        threats.closer_than.return_value = [threat]
        self.bot.threats.return_value = threats
        self.bot.townhalls.ready = [nexus]
        self.bot.structures.return_value.ready = [battery]
        self.bot.get_available_abilities = AsyncMock()

        await prod.handle_battery_overcharge({nexus.tag})

        nexus.assert_not_called()
        self.bot.get_available_abilities.assert_not_awaited()

    async def test_archon_production_does_not_count_morphing_templars_as_unmet_archons(self):
        prod = ProductionManager(self.bot)
        morphing_templars = [
            MagicMock(
                type_id=UnitTypeId.HIGHTEMPLAR,
                orders=[SimpleNamespace(ability=SimpleNamespace(id=AbilityId.MORPH_ARCHON))],
            )
            for _ in range(2)
        ]
        gate = MagicMock(is_powered=True)
        self.bot.strategy_manager = SimpleNamespace(
            desired_observers=0,
            target_colossi=0,
            target_immortals=0,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=2,
            target_stalkers=0,
            max_zealot_share=0.35,
            threat_heavy_air=False,
        )
        self.bot.units.side_effect = lambda unit_type: (
            morphing_templars if unit_type == UnitTypeId.HIGHTEMPLAR else []
        )
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type == UnitTypeId.WARPGATE
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_HIGHTEMPLAR}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        await prod.train_and_warp_army()

        gate.warp_in.assert_not_called()

    async def test_heavy_air_gateway_fallback_prefers_stalker_over_excess_zealot(self):
        prod = ProductionManager(self.bot)
        strat = SimpleNamespace(
            desired_observers=0,
            target_colossi=0,
            target_immortals=0,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=0,
            target_stalkers=10,
            max_zealot_share=0.15,
            threat_heavy_air=True,
        )
        self.bot.strategy_manager = strat
        self.bot.supply_army = 16
        self.bot.townhalls.ready.amount = 1
        stalkers = [SimpleNamespace() for _ in range(12)]
        zealots = [SimpleNamespace() for _ in range(3)]
        self.bot.units.side_effect = lambda unit_type: (
            stalkers if unit_type == UnitTypeId.STALKER else zealots if unit_type == UnitTypeId.ZEALOT else []
        )
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.supply_left = 20
        self.bot.vespene = 0
        gate = MagicMock(is_powered=True)

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type == UnitTypeId.WARPGATE
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_STALKER, AbilityId.WARPGATETRAIN_ZEALOT}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        await prod.train_and_warp_army()

        gate.warp_in.assert_called_once_with(UnitTypeId.STALKER, Point2((40, 40)))

    def _production_structures(self, unit_type, *, pylon, core):
        result = MagicMock()
        result.amount = 0
        result.ready = MagicMock()
        result.ready.amount = 0
        result.ready.idle = []
        result.ready.filter.return_value = [core] if unit_type == UnitTypeId.CYBERNETICSCORE else []
        result.ready.closest_to.return_value = pylon
        structures_exist = unit_type == {UnitTypeId.GATEWAY, UnitTypeId.WARPGATE} or unit_type in {
            UnitTypeId.PYLON,
            UnitTypeId.GATEWAY,
            UnitTypeId.WARPGATE,
            UnitTypeId.CYBERNETICSCORE,
        }
        result.ready.__bool__.return_value = structures_exist
        result.ready.sorted_by_distance_to.return_value = []
        result.ready.random = pylon
        result.__bool__.return_value = structures_exist
        return result

    async def test_army_director_attacking_squad_and_supply(self):
        director = ArmyDirector(self.bot)
        self.bot.supply_used = 140
        self.bot.strategy_manager = SimpleNamespace(timing_attack_supply=140)
        u1 = MagicMock(tag=101, type_id=UnitTypeId.STALKER, health=80, shield=80)
        u2 = MagicMock(tag=102, type_id=UnitTypeId.STALKER, health=80, shield=80)
        u3 = MagicMock(tag=103, type_id=UnitTypeId.STALKER, health=80, shield=80)
        u4 = MagicMock(tag=104, type_id=UnitTypeId.STALKER, health=80, shield=80)
        for u in [u1, u2, u3, u4]:
            u.distance_to.return_value = 5.0

        def create_units_mock(ulist):
            um = MagicMock()
            um.__iter__.return_value = ulist
            um.__len__.return_value = len(ulist)
            um.center = Point2((30, 30))
            um.closer_than.return_value = ulist
            um.filter.side_effect = lambda f: create_units_mock([u for u in ulist if f(u)])
            return um

        units_list = create_units_mock([u1, u2, u3, u4])
        self.bot.units.return_value = units_list
        th1 = MagicMock(position=Point2((20, 20)))
        th_ready = MagicMock()
        th_ready.closest_to.return_value = th1
        th_ready.__iter__.return_value = [th1]
        th_ready.__len__.return_value = 1
        self.bot.townhalls.ready = th_ready
        self.bot.townhalls.__iter__.return_value = [th1]

        # Test attack state activation
        director.update_attack_state()
        self.assertTrue(director.attacking)
        # Test retreat check using calculate_supply_cost without crash
        director.update_attack_state()
        self.assertTrue(director.attacking)

    async def test_minor_expansion_ping_does_not_cancel_active_attack(self):
        director = ArmyDirector(self.bot)
        director.attacking = True
        director.attack_squad_tags = {101, 102, 103, 104}
        self.bot.supply_army = 30
        self.bot.supply_used = 80
        main = MagicMock(position=Point2((20, 20)))
        expansion = MagicMock(position=Point2((80, 80)))
        main.distance_to.return_value = main.position.distance_to(self.bot.start_location)
        expansion.distance_to.return_value = expansion.position.distance_to(self.bot.start_location)
        self.bot.townhalls = [main, expansion]
        director.get_rally_point = lambda: self.bot.start_location

        units = [
            MagicMock(tag=tag, type_id=UnitTypeId.STALKER, position=Point2((40 + tag % 3, 40)))
            for tag in director.attack_squad_tags
        ]
        for unit in units:
            unit.distance_to.side_effect = lambda other, position=unit.position: position.distance_to(
                getattr(other, "position", other)
            )

        def make_units(items):
            collection = MagicMock()
            collection.__iter__.return_value = items
            collection.__len__.return_value = len(items)
            collection.center = Point2((42, 40))
            collection.filter.side_effect = lambda predicate: make_units([unit for unit in items if predicate(unit)])
            collection.closer_than.return_value = []
            return collection

        self.bot.units.return_value = make_units(units)
        poke = MagicMock(
            tag=900,
            type_id=UnitTypeId.MARINE,
            position=Point2((82, 80)),
            is_flying=False,
            can_attack_ground=True,
        )
        poke.distance_to.side_effect = lambda other: poke.position.distance_to(getattr(other, "position", other))
        director.get_defense_threats = lambda: [poke]

        director.update_attack_state()

        self.assertTrue(director.attacking)
        self.assertEqual(director.attack_squad_tags, {unit.tag for unit in units})

    async def test_lethal_main_base_pressure_cancels_active_attack(self):
        director = ArmyDirector(self.bot)
        director.attacking = True
        director.attack_squad_tags = {101, 102, 103}
        self.bot.supply_army = 30
        self.bot.supply_used = 80
        main = MagicMock(position=Point2((20, 20)))
        expansion = MagicMock(position=Point2((80, 80)))
        main.distance_to.return_value = main.position.distance_to(self.bot.start_location)
        expansion.distance_to.return_value = expansion.position.distance_to(self.bot.start_location)
        self.bot.townhalls = [main, expansion]
        director.get_rally_point = lambda: self.bot.start_location
        units = [
            MagicMock(tag=tag, type_id=UnitTypeId.STALKER, position=Point2((40, 40)))
            for tag in director.attack_squad_tags
        ]
        for unit in units:
            unit.distance_to.side_effect = lambda other, position=unit.position: position.distance_to(
                getattr(other, "position", other)
            )
        collection = MagicMock()
        collection.__iter__.return_value = units
        collection.__len__.return_value = len(units)
        collection.center = Point2((40, 40))
        collection.filter.side_effect = lambda predicate: [unit for unit in units if predicate(unit)]
        collection.closer_than.return_value = []
        self.bot.units.return_value = collection
        attacker = MagicMock(
            tag=901,
            type_id=UnitTypeId.SIEGETANKSIEGED,
            position=Point2((24, 20)),
            is_flying=False,
            can_attack_ground=True,
        )
        attacker.distance_to.side_effect = lambda other: attacker.position.distance_to(getattr(other, "position", other))
        director.get_defense_threats = lambda: [attacker]

        director.update_attack_state()

        self.assertFalse(director.attacking)
        self.assertFalse(director.attack_squad_tags)

    async def test_single_marine_near_main_is_not_lethal_pressure(self):
        director = ArmyDirector(self.bot)
        main = MagicMock(position=Point2((20, 20)))
        main.distance_to.return_value = 0
        self.bot.townhalls = [main]
        marine = MagicMock(
            type_id=UnitTypeId.MARINE,
            position=Point2((26, 20)),
            can_attack_ground=True,
        )
        marine.distance_to.return_value = 6

        self.assertFalse(director.is_main_base_under_lethal_pressure([marine]))

    async def test_engagement_win_estimation_and_squad_target(self):
        director = ArmyDirector(self.bot)
        self.bot.scout_manager = ScoutManager(self.bot)
        self.bot.enemy_structures = MagicMock()
        self.bot.enemy_structures.filter.return_value = []
        self.bot.enemy_structures.__bool__.return_value = False
        self.bot.townhalls.ready = []
        self.bot.townhalls.__iter__.return_value = []
        self.bot.units.return_value = []

        # 1. Test combat power evaluation
        stalker = MagicMock(type_id=UnitTypeId.STALKER, health=80, shield=80, can_attack_ground=True, can_attack_air=True)
        marine = MagicMock(type_id=UnitTypeId.MARINE, health=45, shield=0, can_attack_ground=True, can_attack_air=True)
        stalker_power = director.evaluate_unit_power(stalker, is_enemy=False)
        marine_power = director.evaluate_unit_power(marine, is_enemy=True)
        self.assertGreater(stalker_power, marine_power)

        # 2. Test engagement win ratio estimation
        win_ratio = director.estimate_engagement_win_ratio([stalker, stalker], [marine])
        self.assertGreater(win_ratio, 1.5)

        # 3. Test squad target selection prioritizing enemy natural/3rd expansion over spinning
        enemy_natural = Point2((100, 100))
        target = director.get_squad_target()
        self.assertIsNotNone(target)
        self.assertEqual(target, enemy_natural)

    async def test_scout_driven_opening_directives(self):
        strat = StrategyManager(self.bot)
        scout = ScoutManager(self.bot)
        self.bot.scout_manager = scout
        self.bot.enemy_units = []

        # 1. 1-Base Rush detected by Scout -> DEFENSIVE_BLINK_BATTERY_HOLD
        scout.rush_detected = True
        strat.evaluate_threats()
        self.assertEqual(strat.build_path.name, "DEFENSIVE_BLINK_BATTERY_HOLD")
        self.assertEqual(strat.opening_plan.name, "DEFENSIVE_RUSH")
        self.assertTrue(strat.delay_third_base)
        self.assertTrue(strat.prioritize_gateways)
        self.assertTrue(strat.early_shield_battery)

        # 2. Fast Expansion detected by Scout -> THREE_BASE_MACRO_PRISM_TIMING
        scout.rush_detected = False
        scout.is_enemy_one_base = False
        scout.is_enemy_fast_expand = True
        strat.evaluate_threats()
        self.assertEqual(strat.build_path.name, "THREE_BASE_MACRO_PRISM_TIMING")
        self.assertEqual(strat.opening_plan.name, "PUNISH_GREED")
        self.assertFalse(strat.delay_third_base)

    async def test_composition_matrix_and_transitions(self):
        strat = StrategyManager(self.bot)
        scout = ScoutManager(self.bot)
        self.bot.scout_manager = scout
        self.bot.enemy_units = []
        self.bot.townhalls.ready.amount = 3

        # 1. Terran Bio: Colossi + HT (Storm) + Archons
        self.bot.enemy_race = Race.Terran
        strat.threat_bio = True
        strat.threat_mech_armored = False
        strat.threat_heavy_air = False
        strat.update_target_composition()
        self.assertGreater(strat.target_colossi, 0)
        self.assertGreater(strat.target_archons, 0)

        # 2. Heavy Air: Tempests / Carriers / Archons, capped Zealots
        strat.threat_heavy_air = True
        strat.update_target_composition()
        self.assertEqual(strat.target_colossi, 0)
        self.assertGreaterEqual(strat.target_archons, 3)
        self.assertLessEqual(strat.max_zealot_share, 0.20)

    async def test_army_director_launch_deadlock_bypass(self):
        director = ArmyDirector(self.bot)
        self.bot.strategy_manager = StrategyManager(self.bot)
        self.bot.supply_used = 190  # Maxed supply
        self.bot.supply_army = 80
        self.bot.structures = MagicMock()
        self.bot.structures.closer_than.return_value = []
        self.bot.workers = MagicMock()
        self.bot.workers.closer_than.return_value = []

        u1 = MagicMock(tag=101, type_id=UnitTypeId.STALKER, health=80, shield=80)
        u2 = MagicMock(tag=102, type_id=UnitTypeId.CARRIER, health=300, shield=150)
        u3 = MagicMock(tag=103, type_id=UnitTypeId.TEMPEST, health=300, shield=150)

        def create_units_mock(ulist):
            um = MagicMock()
            um.__iter__.return_value = ulist
            um.__len__.return_value = len(ulist)
            um.__bool__.return_value = len(ulist) > 0
            um.center = Point2((30, 30))
            um.closer_than.return_value = []  # Dispersed, fails tight 70% clustering
            um.filter.side_effect = lambda f: create_units_mock([u for u in ulist if f(u)])
            return um

        self.bot.units.return_value = create_units_mock([u1, u2, u3])
        th1 = MagicMock(position=Point2((20, 20)))
        th_ready = MagicMock()
        th_ready.closest_to.return_value = th1
        th_ready.__iter__.return_value = [th1]
        th_ready.__len__.return_value = 1
        self.bot.townhalls.ready = th_ready
        self.bot.townhalls.__iter__.return_value = [th1]

        # Should force launch despite multi-base spread when near maxed
        director.update_attack_state()
        self.assertTrue(director.attacking)
        self.assertEqual(len(director.attack_squad_tags), 3)

    async def test_army_director_bank_bypasses_timing_and_grouping_but_requires_force(self):
        director = ArmyDirector(self.bot)
        self.bot.strategy_manager = SimpleNamespace(timing_attack_supply=115)
        self.bot.supply_used = 84
        self.bot.supply_army = 24
        self.bot.minerals = 4900
        self.bot.vespene = 2200
        self.bot.townhalls = []
        director.get_defense_threats = lambda: []
        director.get_rally_point = lambda: self.bot.start_location

        units = [
            MagicMock(tag=tag, type_id=UnitTypeId.STALKER, health=80, shield=80)
            for tag in range(12)
        ]
        for index, unit in enumerate(units):
            unit.position = Point2((20 + index * 10, 20))
            unit.distance_to.side_effect = lambda other, position=unit.position: position.distance_to(
                getattr(other, "position", other)
            )
        combat_units = MagicMock()
        combat_units.__iter__.return_value = units
        combat_units.__len__.return_value = len(units)
        combat_units.center = Point2((75, 20))
        combat_units.closer_than.return_value = []
        combat_units.filter.side_effect = lambda predicate: [unit for unit in units if predicate(unit)]
        self.bot.units.return_value = combat_units
        self.bot.threats.return_value = []

        director.update_attack_state()

        self.assertTrue(director.attacking)
        self.assertEqual(director.attack_squad_tags, {unit.tag for unit in units})

        weak_director = ArmyDirector(self.bot)
        self.bot.supply_army = 16
        weak_director.get_defense_threats = lambda: []
        weak_director.get_rally_point = lambda: self.bot.start_location
        weak_director.update_attack_state()
        self.assertFalse(weak_director.attacking)

    async def test_archon_morph_and_sweep_index(self):
        director = ArmyDirector(self.bot)
        self.bot.strategy_manager = StrategyManager(self.bot)
        self.bot.scout_manager = ScoutManager(self.bot)
        self.bot.enemy_structures = MagicMock()
        self.bot.enemy_structures.filter.return_value = []
        self.bot.enemy_structures.__bool__.return_value = False
        self.bot.townhalls.ready = []
        self.bot.townhalls.__iter__.return_value = []

        # 1. Test Archon morph with low energy HTs
        ht1 = MagicMock(tag=201, type_id=UnitTypeId.HIGHTEMPLAR, energy=10, orders=[])
        ht2 = MagicMock(tag=202, type_id=UnitTypeId.HIGHTEMPLAR, energy=15, orders=[])
        ht1.distance_to.return_value = 0
        ht2.distance_to.return_value = 0
        self.bot.units.side_effect = lambda unit_type: [ht1, ht2] if unit_type == UnitTypeId.HIGHTEMPLAR else []
        self.bot.state.upgrades.add(UpgradeId.PSISTORMTECH)
        self.bot.strategy_manager.target_archons = 2

        director.micro_high_templars()
        ht1.assert_called_with(AbilityId.MORPH_ARCHON)
        ht2.assert_called_with(AbilityId.MORPH_ARCHON)

        # 2. Test shared sweep state advances waypoint on centroid arrival
        director.search_points = [Point2((50, 50)), Point2((100, 100))]
        director.search_index = 0
        self.bot.is_visible.return_value = True

        # When squad reaches waypoint (50, 50), search_index advances to 1
        combat_unit = MagicMock(tag=101, type_id=UnitTypeId.STALKER)
        combat_unit.distance_to.return_value = 2.0
        um = MagicMock()
        um.__iter__.return_value = [combat_unit]
        um.__len__.return_value = 1
        um.center = Point2((50, 50))
        um.filter.return_value = um
        self.bot.units.side_effect = None
        self.bot.units.return_value = um
        director.attack_squad_tags = {101}

        target = director.get_squad_target()
        self.assertEqual(target, Point2((100, 100)))
        self.assertEqual(director.search_index, 1)

    async def test_stalker_blink_no_structures_and_pathable(self):
        director = ArmyDirector(self.bot)
        self.bot.state.upgrades.add(UpgradeId.BLINKTECH)
        self.bot.in_pathing_grid.return_value = True

        stalker = MagicMock(tag=101, type_id=UnitTypeId.STALKER, health=80, shield=80, position=Point2((20, 20)))
        stalker.shield_percentage = 0.9
        stalker.distance_to.return_value = 7.0

        # Building target: should NOT trigger offensive Blink
        building = MagicMock(tag=501, type_id=UnitTypeId.BARRACKS, position=Point2((27, 20)), is_armored=True, health_percentage=0.2)
        structures_mock = MagicMock()
        structures_mock.filter.return_value = MagicMock(closest_to=MagicMock(return_value=building), __len__=MagicMock(return_value=1), __bool__=MagicMock(return_value=True), __iter__=MagicMock(return_value=[building]))
        structures_mock.closest_to.return_value = building
        structures_mock.__add__.return_value = structures_mock
        self.bot.enemy_structures = structures_mock

        units_mock = MagicMock()
        units_mock.filter.return_value = MagicMock(__len__=MagicMock(return_value=0), __bool__=MagicMock(return_value=False), __iter__=MagicMock(return_value=[]))
        units_mock.__add__.return_value = structures_mock
        self.bot.enemy_units = units_mock

        director.attacking = True
        director.attack_squad_tags = {101}
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.EFFECT_BLINK_STALKER]])

        def units_side_effect(arg):
            if arg == UnitTypeId.STALKER:
                um = MagicMock()
                um.__iter__.return_value = [stalker]
                um.__len__.return_value = 1
                um.__bool__.return_value = True
                um.closer_than.return_value = um
                return um
            return MagicMock(__iter__=lambda s: [], __len__=lambda s: 0, __bool__=lambda s: False)

        self.bot.units = units_side_effect
        await director.micro_stalkers()

        # Confirm blink was not called on structure
        stalker.assert_not_called()

        # Mobile high-priority unit: should trigger offensive Blink
        medivac = MagicMock(tag=502, type_id=UnitTypeId.MEDIVAC, position=Point2((27, 20)), is_armored=True, health=150, shield=0, health_percentage=0.8, is_cloaked=False)
        enemy_units_mock = MagicMock()
        enemy_units_mock.filter.return_value = [medivac]
        enemy_units_mock.__add__.return_value = enemy_units_mock
        enemy_units_mock.closer_than.return_value = [medivac]
        self.bot.enemy_units = enemy_units_mock

        await director.micro_stalkers()
        stalker.assert_called_with(AbilityId.EFFECT_BLINK_STALKER, Point2((26.5, 20.0)))

    async def test_gas_capping_without_mineral_fields_is_safe(self):
        econ = EconomyManager(self.bot)
        nexus = MagicMock()
        nexus.ideal_harvesters = 16
        self.bot.townhalls.ready = [nexus]
        mineral_fields = MagicMock()
        mineral_fields.__bool__.return_value = False
        mineral_fields.closer_than.return_value = [MagicMock()]
        self.bot.mineral_field = mineral_fields
        assimilator = MagicMock()
        assimilator.assigned_harvesters = 2
        assimilator.vespene_contents = 1000
        assimilator.distance_to.return_value = 5
        self.bot.gas_buildings.ready = [assimilator]
        self.bot.gas_buildings.closer_than.return_value = []
        self.bot.vespene_geyser.closer_than.return_value = []
        self.bot.structures.return_value.ready = []
        self.bot.already_pending.return_value = 2
        self.bot.vespene = 900
        self.bot.minerals = 100

        await econ.manage_gas_and_assimilators()

    async def test_fogged_structure_does_not_refresh_and_proxy_expires(self):
        scout = ScoutManager(self.bot)
        position = Point2((30, 30))
        scout.seen_enemy_structures[10] = (UnitTypeId.BARRACKS, position, 100.0)
        fogged_barracks = MagicMock(
            tag=10,
            type_id=UnitTypeId.BARRACKS,
            position=position,
            is_visible=False,
        )
        self.bot.enemy_structures = [fogged_barracks]
        self.bot.enemy_units = []
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.is_visible.return_value = False
        self.bot.time = 200.0

        scout.update_enemy_ledger()
        self.assertEqual(scout.seen_enemy_structures[10][2], 100.0)
        self.assertTrue(scout.proxy_detected)

        self.bot.time = 281.0
        scout.update_enemy_ledger()
        self.assertFalse(scout.proxy_detected)
        self.assertEqual(scout.get_active_structures(), [])

    async def test_enemy_main_uses_scanned_start_not_first_candidate(self):
        scout = ScoutManager(self.bot)
        starts = [Point2((100, 100)), Point2((120, 120))]
        self.bot.enemy_start_locations = starts
        self.bot.enemy_structures = [
            MagicMock(
                tag=11,
                type_id=UnitTypeId.COMMANDCENTER,
                position=starts[1],
                is_visible=True,
            )
        ]
        self.bot.enemy_units = []
        self.bot.is_visible.return_value = False

        scout.update_enemy_ledger()

        self.assertEqual(scout.get_enemy_main_location(), starts[1])
        self.assertTrue(scout.enemy_base_seen)

    async def test_static_cannon_is_a_direct_base_threat(self):
        director = ArmyDirector(self.bot)
        nexus = MagicMock(position=Point2((20, 20)))
        cannon = MagicMock(
            tag=50,
            type_id=UnitTypeId.PHOTONCANNON,
            position=Point2((32, 20)),
            is_visible=True,
            is_flying=False,
            can_attack_ground=True,
            can_attack_air=False,
        )
        cannon.distance_to.return_value = 12
        self.bot.townhalls.__iter__.return_value = [nexus]
        self.bot.enemy_structures = [cannon]
        self.bot.structures.closer_than.return_value = []
        director.attacking = True

        threats = director.get_defense_threats()

        self.assertEqual(len(threats), 1)
        self.assertTrue(director.should_respond_to_defense(threats))

    async def test_target_selection_does_not_reserve_unissued_damage(self):
        director = ArmyDirector(self.bot)
        stalker = MagicMock(
            type_id=UnitTypeId.STALKER,
            can_attack_air=True,
            can_attack_ground=True,
            is_flying=False,
        )
        marine = MagicMock(
            tag=60,
            type_id=UnitTypeId.MARINE,
            is_cloaked=False,
            is_revealed=True,
            is_flying=False,
            is_armored=False,
            is_light=True,
            health=45,
            shield=0,
        )
        stalker.distance_to.return_value = 5

        target = director.select_best_target(stalker, [marine])

        self.assertIs(target, marine)
        self.assertEqual(director.damage_queued, {})
        director.issue_attack(stalker, marine)
        self.assertGreater(director.damage_queued[60], 0)

    async def test_archon_quota_does_not_morph_extra_pair(self):
        director = ArmyDirector(self.bot)
        self.bot.strategy_manager = SimpleNamespace(target_archons=1, target_high_templars=0)
        self.bot.townhalls.ready = []
        templars = [
            MagicMock(tag=tag, type_id=UnitTypeId.HIGHTEMPLAR, energy=100, orders=[])
            for tag in range(70, 74)
        ]
        for templar in templars:
            templar.distance_to.return_value = 0
        self.bot.units.side_effect = lambda unit_type: templars if unit_type == UnitTypeId.HIGHTEMPLAR else []
        self.bot.enemy_structures = []

        director.micro_high_templars()

        merged_templars = [
            templar for templar in templars
            if any(call.args and call.args[0] == AbilityId.MORPH_ARCHON for call in templar.call_args_list)
        ]
        self.assertEqual(len(merged_templars), 2)
        for templar in merged_templars:
            self.assertEqual(templar.call_args.args, (AbilityId.MORPH_ARCHON,))
            self.assertEqual(templar.call_args.kwargs, {})

    async def test_probe_scout_continues_after_220_until_enemy_is_confirmed(self):
        scout_manager = ScoutManager(self.bot)
        self.bot.time = 230.0
        self.bot.supply_workers = 20
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = []
        self.bot.game_info.map_center = Point2((70, 70))
        probe = MagicMock(tag=80, shield_health_percentage=1.0)
        probe.distance_to.return_value = 20
        self.bot.workers.gathering = MagicMock()
        self.bot.workers.gathering.__bool__.return_value = True
        self.bot.workers.gathering.closest_to.return_value = probe
        self.bot.workers.find_by_tag.return_value = probe
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats

        await scout_manager.scout_probe()

        self.assertEqual(scout_manager.scout_tag, probe.tag)
        probe.move.assert_called_once()

    async def test_probe_scout_does_not_retry_after_death_past_220(self):
        scout_manager = ScoutManager(self.bot)
        self.bot.debug_chat = AsyncMock()
        scout_manager.scout_tag = 80
        self.bot.time = 230.0
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = []
        self.bot.game_info.map_center = Point2((70, 70))
        self.bot.workers.find_by_tag.return_value = None

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        self.assertEqual(scout_manager.scout_died_time, 230.0)

        probe = MagicMock(tag=81, shield_health_percentage=1.0)
        probe.distance_to.return_value = 20
        self.bot.time = 256.0
        self.bot.workers.gathering = MagicMock()
        self.bot.workers.gathering.__bool__.return_value = True
        self.bot.workers.gathering.closest_to.return_value = probe
        self.bot.workers.find_by_tag.return_value = probe
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        self.bot.time = 291.0
        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        probe.move.assert_not_called()

    async def test_probe_scout_is_not_redispatched_after_death(self):
        scout_manager = ScoutManager(self.bot)
        scout_manager.scout_died_time = 100.0
        scout_manager.last_probe_end_reason = "probe_lost"
        self.bot.time = 161.0
        self.bot.supply_workers = 30
        self.bot.minerals = 1000
        self.bot.debug_chat = AsyncMock()
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = []
        self.bot.game_info.map_center = Point2((70, 70))
        probe = MagicMock(tag=93, shield_health_percentage=1.0)
        probe.shield_health_percentage = 1.0
        probe.distance_to.return_value = 20
        self.bot.workers.gathering = MagicMock()
        self.bot.workers.gathering.__bool__.return_value = True
        self.bot.workers.gathering.closest_to.return_value = probe

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        probe.move.assert_not_called()
        self.bot.debug_chat.assert_not_awaited()

    async def test_observer_reconnoiters_enemy_start_after_probe_loss(self):
        scout_manager = ScoutManager(self.bot)
        scout_manager.probe_scout_dispatched = True
        scout_manager.scout_died_time = 230.0
        scout_manager.enemy_natural_confirmed = False
        self.bot.time = 240.0
        enemy_start = Point2((120, 120))
        self.bot.enemy_start_locations = [enemy_start]
        self.bot.expansion_locations_list = []
        observer = MagicMock(tag=71)
        observer.distance_to.return_value = 30
        self.bot.units.side_effect = lambda unit_type: [observer] if unit_type == UnitTypeId.OBSERVER else []
        threats = MagicMock()
        threats.filter.return_value = []
        self.bot.threats.return_value = threats

        scout_manager.micro_observers()

        observer.move.assert_called_once_with(enemy_start)

    async def test_enemy_natural_confirmation_survives_probe_loss(self):
        scout_manager = ScoutManager(self.bot)
        scout_manager.probe_scout_dispatched = True
        scout_manager.scout_died_time = 230.0
        scout_manager.scout_tag = None
        self.bot.time = 250.0
        main = MagicMock(
            tag=701,
            type_id=UnitTypeId.HATCHERY,
            position=Point2((120, 120)),
            is_visible=True,
        )
        natural = MagicMock(
            tag=702,
            type_id=UnitTypeId.HATCHERY,
            position=Point2((100, 100)),
            is_visible=True,
        )
        self.bot.enemy_structures = [main, natural]
        self.bot.enemy_units = []
        self.bot.is_visible.return_value = False

        scout_manager.update_enemy_ledger()

        self.assertTrue(scout_manager.enemy_natural_confirmed)
        self.assertEqual(scout_manager.enemy_natural_time, 250.0)

    async def test_expired_enemy_composition_is_reported_as_historical(self):
        scout_manager = ScoutManager(self.bot)
        self.bot.time = 50.0
        marine = MagicMock(
            tag=801,
            type_id=UnitTypeId.MARINE,
            position=Point2((110, 110)),
            is_visible=True,
        )
        self.bot.enemy_units = [marine]
        self.bot.enemy_structures = []
        self.bot.is_visible.return_value = False
        scout_manager.update_enemy_ledger()

        self.bot.time = 200.0
        self.bot.enemy_units = []
        scout_manager.update_enemy_ledger()

        status = scout_manager.get_enemy_composition_status()

        self.assertIn("Last seen", status)
        self.assertIn("MARINE", status)
        self.assertNotEqual(status, "None scouted")

    async def test_late_mech_defense_merges_archon_pair_despite_templar_quota(self):
        director = ArmyDirector(self.bot)
        director.base_defense_active = True
        self.bot.enemy_race = Race.Terran
        self.bot.vespene = 100
        self.bot.strategy_manager = SimpleNamespace(
            target_archons=0,
            target_high_templars=3,
            threat_mech_armored=True,
        )
        templars = [
            MagicMock(tag=tag, type_id=UnitTypeId.HIGHTEMPLAR, energy=80, orders=[])
            for tag in (901, 902, 903)
        ]
        for templar in templars:
            templar.distance_to.return_value = 0
        self.bot.units.side_effect = lambda unit_type: templars if unit_type == UnitTypeId.HIGHTEMPLAR else []
        self.bot.townhalls.ready = []
        self.bot.townhalls.__iter__.return_value = []
        self.bot.state.upgrades = set()
        director.get_rally_point = lambda: self.bot.start_location
        director.get_squad_center = lambda: self.bot.start_location
        director.get_defense_threats = lambda: []
        director.move_to_retreat = lambda _unit: False

        director.micro_high_templars()

        merged_templars = [
            templar for templar in templars
            if any(call.args and call.args[0] == AbilityId.MORPH_ARCHON for call in templar.call_args_list)
        ]
        self.assertEqual(len(merged_templars), 2)
        for templar in merged_templars:
            self.assertEqual(templar.call_args.args, (AbilityId.MORPH_ARCHON,))
            self.assertEqual(templar.call_args.kwargs, {})

    async def test_high_gas_bank_allows_archon_merge_while_preserving_one_templar(self):
        director = ArmyDirector(self.bot)
        self.bot.strategy_manager = SimpleNamespace(target_archons=1, target_high_templars=3)
        self.bot.minerals = 2000
        self.bot.vespene = 1200
        hts = [
            MagicMock(tag=tag, type_id=UnitTypeId.HIGHTEMPLAR, energy=80, orders=[])
            for tag in (301, 302, 303)
        ]
        for ht in hts:
            ht.distance_to.return_value = 0
        self.bot.units.side_effect = lambda unit_type: hts if unit_type == UnitTypeId.HIGHTEMPLAR else []
        self.bot.townhalls.ready = []
        self.bot.townhalls.__iter__.return_value = []
        self.bot.threats.return_value = []
        self.bot.state.upgrades = set()

        director.micro_high_templars()

        self.assertEqual(sum(ht.called for ht in hts), 2)

        low_bank_director = ArmyDirector(self.bot)
        self.bot.minerals = 1000
        self.bot.vespene = 900
        for ht in hts:
            ht.reset_mock()
        low_bank_director.micro_high_templars()
        self.assertTrue(all(not ht.called for ht in hts))

    async def test_high_bank_increases_archon_demand_and_warps_high_templars(self):
        prod = ProductionManager(self.bot)
        strat = StrategyManager(self.bot)
        strat.target_archons = 1
        strat.target_high_templars = 0
        strat.target_colossi = 0
        strat.target_immortals = 0
        strat.target_tempests = 0
        strat.target_carriers = 0
        strat.target_voidrays = 0
        strat.target_stalkers = 0
        strat.max_zealot_share = 0.0
        self.bot.strategy_manager = strat
        self.bot.minerals = 2000
        self.bot.vespene = 1200
        self.bot.supply_army = 40
        self.bot.supply_left = 20
        self.bot.townhalls.ready = []
        self.bot.units.side_effect = lambda unit_type: []
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True

        gate = MagicMock(is_powered=True)

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type in {
                UnitTypeId.WARPGATE,
                UnitTypeId.TEMPLARARCHIVE,
            }
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_HIGHTEMPLAR}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        self.assertEqual(strat.get_effective_archon_target(), 2)
        await prod.train_and_warp_army()

        gate.warp_in.assert_called_once_with(UnitTypeId.HIGHTEMPLAR, Point2((40, 40)))

    async def test_mineral_bank_fallback_warps_zealot_when_composition_cap_is_met(self):
        prod = ProductionManager(self.bot)
        self.bot.strategy_manager = SimpleNamespace(
            desired_observers=0,
            target_colossi=0,
            target_immortals=0,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=0,
            target_stalkers=0,
            max_zealot_share=0.0,
            threat_heavy_air=False,
        )
        self.bot.minerals = 2500
        self.bot.vespene = 500
        self.bot.supply_army = 30
        self.bot.supply_left = 20
        self.bot.townhalls.ready = []
        self.bot.units.side_effect = lambda unit_type: []
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        gate = MagicMock(is_powered=True)

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type == UnitTypeId.WARPGATE
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_ZEALOT}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        await prod.train_and_warp_army()

        gate.warp_in.assert_called_once_with(UnitTypeId.ZEALOT, Point2((40, 40)))

    async def test_probe_latches_verified_natural_and_does_not_dispatch_after_intel_expires(self):
        scout_manager = ScoutManager(self.bot)
        self.bot.enemy_structures = [
            SimpleNamespace(
                tag=91,
                type_id=UnitTypeId.COMMANDCENTER,
                position=Point2((120, 120)),
                is_visible=True,
            ),
            SimpleNamespace(
                tag=92,
                type_id=UnitTypeId.COMMANDCENTER,
                position=Point2((90, 90)),
                is_visible=True,
            ),
        ]
        self.bot.enemy_units = []
        self.bot.is_visible.return_value = False
        self.bot.debug_chat = AsyncMock()

        scout_manager.update_enemy_ledger()

        self.assertTrue(scout_manager.enemy_natural_confirmed)
        self.assertEqual(scout_manager.enemy_natural_time, self.bot.time)

        self.bot.time = 500.0
        self.bot.supply_workers = 30
        self.bot.enemy_structures = []
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = []
        self.bot.game_info.map_center = Point2((70, 70))
        self.bot.workers.gathering = [MagicMock(tag=93)]

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)

    async def test_defense_hysteresis_keeps_local_defenders_and_preserves_attack_squad(self):
        director = ArmyDirector(self.bot)
        nexus = SimpleNamespace(tag=1, position=Point2((20, 20)), health=100, shield=100)
        poke = SimpleNamespace(
            tag=50,
            type_id=UnitTypeId.MEDIVAC,
            position=Point2((24, 20)),
            is_flying=True,
            can_attack_ground=False,
            can_attack_air=False,
        )
        poke.distance_to = lambda other: poke.position.distance_to(getattr(other, "position", other))
        main_unit = SimpleNamespace(tag=10, position=Point2((80, 80)))
        defender_one = SimpleNamespace(tag=11, position=Point2((25, 20)))
        defender_two = SimpleNamespace(tag=12, position=Point2((30, 20)))
        for unit in (main_unit, defender_one, defender_two):
            unit.distance_to = lambda other, unit=unit: unit.position.distance_to(getattr(other, "position", other))
        threats = MagicMock()
        threats.__iter__.return_value = [poke]
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats
        self.bot.townhalls = [nexus]
        self.bot.workers = []
        self.bot.enemy_structures = []
        self.bot.units.return_value = [main_unit, defender_one, defender_two]
        director.attacking = True
        director.attack_squad_tags = {main_unit.tag}

        director.update_defense_state()

        self.assertTrue(director.base_defense_active)
        self.assertFalse(director.should_respond_to_defense([poke]))
        self.assertNotIn(main_unit.tag, director.defense_squad_tags)
        self.assertEqual(director.defense_squad_tags, {defender_one.tag, defender_two.tag})

        threats.__iter__.return_value = []
        self.bot.time = 204.0
        director.update_defense_state()
        self.assertTrue(director.base_defense_active)
        self.bot.time = 211.9
        director.update_defense_state()
        self.assertTrue(director.base_defense_active)
        self.bot.time = 212.0
        director.update_defense_state()
        self.assertFalse(director.base_defense_active)

    async def test_defense_hysteresis_resets_clear_timer_when_base_takes_damage(self):
        director = ArmyDirector(self.bot)
        nexus = SimpleNamespace(tag=1, position=Point2((20, 20)), health=100, shield=100)
        defender = SimpleNamespace(tag=11, position=Point2((20, 22)))
        defender.distance_to = lambda other: defender.position.distance_to(getattr(other, "position", other))
        threats = MagicMock()
        threats.__iter__.return_value = []
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats
        self.bot.townhalls = [nexus]
        self.bot.workers = []
        self.bot.enemy_structures = []
        self.bot.units.return_value = [defender]
        director.update_defense_state()

        director.base_defense_active = True
        director.defense_clear_since = 200.0
        self.bot.time = 207.0
        nexus.health = 90
        director.update_defense_state()

        self.assertTrue(director.base_defense_active)
        self.assertIsNone(director.defense_clear_since)

        self.bot.time = 214.0
        director.update_defense_state()
        self.assertEqual(director.defense_clear_since, 214.0)
        self.bot.time = 221.9
        director.update_defense_state()
        self.assertTrue(director.base_defense_active)
        self.bot.time = 222.0
        director.update_defense_state()
        self.assertFalse(director.base_defense_active)

    async def test_probe_scout_timeout_returns_probe_to_mining_without_confirming_natural(self):
        scout_manager = ScoutManager(self.bot)
        scout_manager.scout_tag = 80
        scout_manager.probe_scout_start_time = 0.0
        self.bot.time = 181.0
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.workers.find_by_tag.return_value = probe = MagicMock(tag=80)
        self.bot.debug_chat = AsyncMock()
        nexus = MagicMock()
        nexus.position = Point2((20, 20))
        self.bot.townhalls.ready = MagicMock()
        self.bot.townhalls.ready.__bool__.return_value = True
        self.bot.townhalls.ready.closest_to.return_value = nexus
        mineral_patch = MagicMock()
        minerals = MagicMock()
        minerals.__bool__.return_value = True
        minerals.closest_to.return_value = mineral_patch
        self.bot.mineral_field.closer_than.return_value = minerals
        self.bot.mineral_field.closest_to.return_value = mineral_patch

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        self.assertIsNone(scout_manager.enemy_natural_time)
        self.assertEqual(scout_manager.scout_died_time, 181.0)
        probe.gather.assert_called_once_with(mineral_patch)
        probe.move.assert_not_called()

    async def test_probe_retires_after_non_start_base_is_found_and_does_not_restart(self):
        scout_manager = ScoutManager(self.bot)
        scout_manager.enemy_main_location = Point2((120, 120))
        scout_manager.enemy_base_seen = True
        scout_manager.enemy_natural_time = 180.0
        scout_manager.enemy_natural_confirmed = True
        scout_manager.seen_enemy_structures = {
            81: (UnitTypeId.COMMANDCENTER, Point2((120, 120)), 190.0),
            82: (UnitTypeId.COMMANDCENTER, Point2((100, 100)), 190.0),
        }
        self.bot.time = 200.0
        self.bot.enemy_start_locations = [Point2((120, 120))]

        probe = MagicMock(tag=82, shield_health_percentage=1.0)
        probe.distance_to.return_value = 20
        self.bot.workers.find_by_tag.return_value = probe
        self.bot.townhalls.ready = []
        self.bot.debug_chat = AsyncMock()
        self.bot.enemy_structures = []
        scout_manager.scout_tag = probe.tag

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        probe.move.assert_not_called()

        # A confirmed natural remains latched after the ledger expires.
        self.bot.time = 500.0
        self.bot.supply_workers = 30
        self.bot.workers.gathering = MagicMock()
        self.bot.workers.gathering.__bool__.return_value = True
        replacement = MagicMock(tag=83, shield_health_percentage=1.0)
        replacement.distance_to.return_value = 20
        self.bot.workers.gathering.closest_to.return_value = replacement
        self.bot.workers.find_by_tag.return_value = replacement
        self.bot.expansion_locations_list = []
        self.bot.game_info.map_center = Point2((70, 70))
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        replacement.move.assert_not_called()

    async def test_probe_does_not_retire_when_enemy_main_is_seen_but_natural_is_unconfirmed(self):
        scout_manager = ScoutManager(self.bot)
        enemy_main = Point2((120, 120))
        scout_manager.enemy_main_location = enemy_main
        scout_manager.enemy_base_seen = True
        scout_manager.seen_enemy_structures = {
            81: (UnitTypeId.COMMANDCENTER, enemy_main, 190.0),
        }
        scout_manager.probe_waypoints = [enemy_main, Point2((100, 100))]
        scout_manager.current_waypoint_idx = 1
        scout_manager.scout_tag = 82
        self.bot.time = 200.0
        self.bot.enemy_start_locations = [enemy_main]
        self.bot.workers.find_by_tag.return_value = MagicMock(
            tag=82,
            shield_health_percentage=1.0,
            distance_to=MagicMock(return_value=20),
        )
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats

        await scout_manager.scout_probe()

        self.assertEqual(scout_manager.scout_tag, 82)
        self.bot.workers.find_by_tag.return_value.move.assert_called_once_with(Point2((100, 100)))

    async def test_probe_does_not_retry_after_base_seen_if_natural_is_unconfirmed(self):
        scout_manager = ScoutManager(self.bot)
        self.bot.debug_chat = AsyncMock()
        scout_manager.enemy_base_seen = True
        scout_manager.scout_died_time = 230.0
        self.bot.time = 256.0
        self.bot.supply_workers = 20
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = []
        self.bot.game_info.map_center = Point2((70, 70))
        probe = MagicMock(tag=83, shield_health_percentage=1.0)
        probe.distance_to.return_value = 20
        self.bot.workers.gathering = MagicMock()
        self.bot.workers.gathering.__bool__.return_value = True
        self.bot.workers.gathering.closest_to.return_value = probe
        self.bot.workers.find_by_tag.return_value = probe
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats

        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        self.bot.time = 291.0
        self.bot.supply_workers = 22
        await scout_manager.scout_probe()

        self.assertIsNone(scout_manager.scout_tag)
        probe.move.assert_not_called()

    async def test_expansion_requires_saturation_and_an_established_army(self):
        econ = EconomyManager(self.bot)
        bases = [
            MagicMock(ideal_harvesters=16, assigned_harvesters=10, position=Point2((20, 20))),
            MagicMock(ideal_harvesters=16, assigned_harvesters=10, position=Point2((40, 20))),
        ]
        for base in bases:
            base.distance_to.return_value = 40
        self.bot.townhalls.ready = bases
        self.bot.townhalls.__iter__.return_value = bases
        self.bot.mineral_field.closer_than.return_value = [MagicMock() for _ in range(8)]
        self.bot.townhalls.closer_than.return_value = []
        self.bot.enemy_units.closer_than.return_value = []
        self.bot.enemy_structures.closer_than.return_value = []
        self.bot.expansion_locations_list = [Point2((60, 60))]
        self.bot.already_pending.return_value = 0
        self.bot.strategy_manager = SimpleNamespace(delay_third_base=False, opening_plan=SimpleNamespace(name="STANDARD"))
        self.bot.build = AsyncMock(return_value=True)
        self.bot.time = 600.0
        self.bot.minerals = 1000
        self.bot.supply_army = 60

        await econ.expand()

        self.bot.build.assert_not_awaited()

        for base in bases:
            base.assigned_harvesters = base.ideal_harvesters
        self.bot.supply_army = 20

        await econ.expand()

        self.bot.build.assert_not_awaited()

        self.bot.supply_army = 40

        await econ.expand()

        self.bot.build.assert_awaited_once_with(UnitTypeId.NEXUS, Point2((60, 60)), max_distance=5)

    async def test_expansion_allows_recovery_when_all_bases_are_mined_out(self):
        econ = EconomyManager(self.bot)
        self.bot.townhalls.ready = []
        self.bot.townhalls.__iter__.return_value = []
        self.bot.mineral_field.closer_than.return_value = []
        self.bot.townhalls.closer_than.return_value = []
        self.bot.enemy_units.closer_than.return_value = []
        self.bot.enemy_structures.closer_than.return_value = []
        self.bot.expansion_locations_list = [Point2((60, 60))]
        self.bot.already_pending.return_value = 0
        self.bot.strategy_manager = SimpleNamespace(delay_third_base=False, opening_plan=SimpleNamespace(name="STANDARD"))
        self.bot.build = AsyncMock(return_value=True)
        self.bot.supply_army = 0

        await econ.expand()

        self.bot.build.assert_awaited_once_with(UnitTypeId.NEXUS, Point2((60, 60)), max_distance=5)

    async def test_nexus_saving_applies_reserve_to_army_units_without_urgent_need(self):
        bot = AlphaStarWannabe.__new__(AlphaStarWannabe)
        bot.economy_manager = EconomyManager(bot)
        bot.economy_manager.saving_for_nexus = True
        bot.minerals = 100
        bot.calculate_cost = MagicMock(return_value=SimpleNamespace(minerals=125))

        with patch("sc2.bot_ai.BotAI.can_afford", return_value=True):
            self.assertFalse(bot.can_afford(UnitTypeId.STALKER))

    async def test_nexus_saving_exempts_spending_for_defense_not_timing_deficit(self):
        bot = AlphaStarWannabe.__new__(AlphaStarWannabe)
        bot.economy_manager = EconomyManager(bot)
        bot.economy_manager.saving_for_nexus = True
        bot.minerals = 480
        bot.calculate_cost = MagicMock(return_value=SimpleNamespace(minerals=100))
        bot.strategy_manager = SimpleNamespace(timing_attack_supply=60)
        bot.supply_army = 30
        bot.army_director = SimpleNamespace(get_defense_threats=lambda: [])

        with patch("sc2.bot_ai.BotAI.can_afford", return_value=True):
            self.assertFalse(bot.can_afford(UnitTypeId.ROBOTICSFACILITY))

            bot.army_director.get_defense_threats = lambda: [object()]
            self.assertTrue(bot.can_afford(UnitTypeId.ROBOTICSFACILITY))

    async def test_nexus_saving_relief_is_temporary_and_nexus_saving_recovers(self):
        econ = EconomyManager(self.bot)
        self.bot.townhalls.ready = []
        self.bot.townhalls.__iter__.return_value = []
        self.bot.mineral_field.closer_than.return_value = []
        self.bot.townhalls.closer_than.return_value = []
        self.bot.enemy_units.closer_than.return_value = []
        self.bot.enemy_structures.closer_than.return_value = []
        self.bot.expansion_locations_list = [Point2((60, 60))]
        self.bot.already_pending.return_value = 0
        self.bot.strategy_manager = SimpleNamespace(
            delay_third_base=False,
            opening_plan=SimpleNamespace(name="STANDARD"),
            timing_attack_supply=0,
        )
        self.bot.army_director = SimpleNamespace(get_defense_threats=lambda: [])
        self.bot.supply_army = 0
        self.bot.saving_for_nexus_stall_count = 0
        self.bot.saving_for_nexus_total_stall_time = 0.0
        self.bot.can_afford.return_value = False

        self.bot.time = 200.0
        await econ.expand()
        self.assertTrue(econ.saving_for_nexus)

        self.bot.time = 226.0
        await econ.expand()
        self.assertEqual(self.bot.saving_for_nexus_stall_count, 1)
        self.assertFalse(econ.saving_for_nexus)

        self.bot.time = 227.0
        await econ.expand()
        self.assertTrue(econ.saving_for_nexus)

        self.bot.time = 253.0
        await econ.expand()
        self.assertFalse(econ.saving_for_nexus)
        self.assertEqual(self.bot.saving_for_nexus_stall_count, 2)
        self.assertTrue(econ.has_urgent_military_need())

        self.bot.time = 254.0
        await econ.expand()
        self.assertFalse(econ.saving_for_nexus)

        self.bot.time = 314.0
        self.bot.can_afford.return_value = True
        self.bot.build = AsyncMock(return_value=True)
        await econ.expand()
        self.bot.build.assert_awaited_once_with(UnitTypeId.NEXUS, Point2((60, 60)), max_distance=5)
        self.assertEqual(econ.nexus_saving_stall_debt, 0.0)

    async def test_battery_energy_recharge_is_issued_without_target(self):
        prod = ProductionManager(self.bot)
        battery = MagicMock()
        nexus = MagicMock(tag=4, energy=100)
        self.bot.time = 10.0
        self.bot.threats.return_value = MagicMock()
        self.bot.threats.return_value.__bool__.return_value = True
        self.bot.threats.return_value.closer_than.return_value = [object()]
        self.bot.structures.return_value.ready = [battery]
        self.bot.townhalls.ready = [nexus]
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.ENERGYRECHARGE_ENERGYRECHARGE]])

        await prod.handle_battery_overcharge()

        nexus.assert_called_once_with(AbilityId.ENERGYRECHARGE_ENERGYRECHARGE)

    async def test_debug_chat_reports_strategy_defense_and_attack_transitions(self):
        bot = AlphaStarWannabe.__new__(AlphaStarWannabe)
        bot.strategy_manager = SimpleNamespace(timing_phase_name="Robo-First Safety")
        bot.army_director = SimpleNamespace(attacking=False, base_defense_active=False)
        bot.last_debug_strategy = None
        bot.last_debug_defending = None
        bot.last_debug_attacking = None
        bot.debug_chat = AsyncMock()

        await bot.report_debug_transitions()

        bot.army_director.attacking = True
        bot.army_director.base_defense_active = True
        await bot.report_debug_transitions()

        categories = [call.args[0] for call in bot.debug_chat.await_args_list]
        self.assertEqual(categories, ["STRATEGY", "DEFENSE", "ATTACK"])

    async def test_counter_tech_caps_stalkers_for_warp_gates_and_gateways(self):
        for use_warp_gate in (True, False):
            with self.subTest(use_warp_gate=use_warp_gate):
                prod = ProductionManager(self.bot)
                self.bot.strategy_manager = SimpleNamespace(
                    desired_observers=0,
                    target_colossi=0,
                    target_immortals=0,
                    target_tempests=0,
                    target_carriers=0,
                    target_voidrays=0,
                    target_high_templars=0,
                    target_archons=0,
                    target_stalkers=10,
                    max_zealot_share=0.0,
                    threat_heavy_air=False,
                    threat_bio=True,
                )
                self.bot.supply_army = 40
                self.bot.supply_left = 20
                self.bot.state.upgrades = set()
                self.bot.can_afford.return_value = True
                self.bot.already_pending.return_value = 0
                self.bot.calculate_supply_cost.side_effect = lambda unit_type: 2 if unit_type == UnitTypeId.STALKER else 0
                stalkers = [SimpleNamespace() for _ in range(10)]

                def units(unit_type):
                    if unit_type == UnitTypeId.STALKER:
                        return stalkers
                    return []

                self.bot.units.side_effect = units
                gate = MagicMock(is_powered=True)

                def structures(unit_type):
                    result = MagicMock()
                    result.ready = MagicMock()
                    result.ready.idle = [gate] if unit_type == UnitTypeId.GATEWAY and not use_warp_gate else []
                    result.ready.__bool__.return_value = (
                        unit_type == UnitTypeId.ROBOTICSFACILITY
                        or (unit_type == UnitTypeId.WARPGATE and use_warp_gate)
                        or (unit_type == UnitTypeId.GATEWAY and not use_warp_gate)
                    )
                    result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE and use_warp_gate else []
                    return result

                self.bot.structures.side_effect = structures
                self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_STALKER}])
                self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
                prod.get_warp_target = lambda: Point2((40, 40))

                await prod.train_and_warp_army()

                self.assertNotIn(
                    UnitTypeId.STALKER,
                    [call.args[0] for call in gate.train.call_args_list],
                )
                gate.warp_in.assert_not_called()

    async def test_ladder_runner_uses_deterministic_realtime_false_and_single_replay_hook(self):
        with (
            patch("bot.ladder_tester.maps.get", return_value=object()),
            patch("bot.ladder_tester.run_game", return_value="Victory") as run_game,
        ):
            run_ladder_regression_matrix(
                maps_list=["HonorgroundsLE"],
                races=[Race.Terran],
                difficulties=[Difficulty.VeryHard],
            )

        run_game.assert_called_once()
        self.assertFalse(run_game.call_args.kwargs["realtime"])
        expected_seed = zlib.crc32(b"HonorgroundsLE|Terran|VeryHard") & 0x7FFFFFFF
        self.assertEqual(run_game.call_args.kwargs["random_seed"], expected_seed)

    async def test_heavy_air_keeps_warping_stalkers_past_composition_quota(self):
        prod = ProductionManager(self.bot)
        strat = SimpleNamespace(
            desired_observers=0,
            target_colossi=0,
            target_immortals=0,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=0,
            target_stalkers=10,
            max_zealot_share=0.15,
            threat_heavy_air=True,
        )
        self.bot.strategy_manager = strat
        stalkers = [SimpleNamespace() for _ in range(10)]
        self.bot.units.side_effect = lambda unit_type: stalkers if unit_type == UnitTypeId.STALKER else []
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.supply_left = 20
        self.bot.vespene = 0
        gate = MagicMock(is_powered=True)
        gate_collection = MagicMock()
        gate_collection.filter.return_value = [gate]

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type == UnitTypeId.WARPGATE
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_STALKER}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        await prod.train_and_warp_army()

        gate.warp_in.assert_called_once_with(UnitTypeId.STALKER, Point2((40, 40)))

    async def test_low_gas_mineral_dump_still_builds_zealots_within_share_target(self):
        prod = ProductionManager(self.bot)
        self.bot.strategy_manager = SimpleNamespace(
            desired_observers=0,
            target_colossi=0,
            target_immortals=0,
            target_tempests=0,
            target_carriers=0,
            target_voidrays=0,
            target_high_templars=0,
            target_archons=0,
            target_stalkers=0,
            max_zealot_share=0.35,
            threat_heavy_air=False,
        )
        self.bot.units.return_value = []
        self.bot.already_pending.return_value = 0
        self.bot.can_afford.return_value = True
        self.bot.minerals = 500
        self.bot.vespene = 0
        self.bot.supply_left = 20
        gate = MagicMock(is_powered=True)

        def structures(unit_type):
            result = MagicMock()
            result.ready = MagicMock()
            result.ready.idle = []
            result.ready.__bool__.return_value = unit_type == UnitTypeId.WARPGATE
            result.ready.filter.return_value = [gate] if unit_type == UnitTypeId.WARPGATE else []
            return result

        self.bot.structures.side_effect = structures
        self.bot.get_available_abilities = AsyncMock(return_value=[{AbilityId.WARPGATETRAIN_ZEALOT}])
        self.bot.find_placement = AsyncMock(return_value=Point2((40, 40)))
        prod.get_warp_target = lambda: Point2((40, 40))

        await prod.train_and_warp_army()

        gate.warp_in.assert_called_once_with(UnitTypeId.ZEALOT, Point2((40, 40)))

    async def test_rally_point_avoids_blocked_and_threatened_forward_tile(self):
        director = ArmyDirector(self.bot)
        base = SimpleNamespace(position=Point2((20, 20)))
        ready_bases = MagicMock()
        ready_bases.__bool__.return_value = True
        ready_bases.__iter__.return_value = [base]
        ready_bases.closest_to.return_value = base
        self.bot.townhalls.ready = ready_bases
        self.bot.start_location = Point2((20, 20))
        self.bot.enemy_start_locations = [Point2((100, 20))]
        self.bot.game_info.map_center = Point2((50, 50))
        self.bot.scout_manager = None
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.side_effect = lambda point: point.x < 27 and point.y < 21
        danger = SimpleNamespace(position=Point2((20, 20)))
        threats = MagicMock()
        threats.closer_than.side_effect = lambda radius, point: (
            [danger] if point.distance_to(danger.position) < radius else []
        )
        self.bot.threats.return_value = threats

        rally = director.get_rally_point()

        self.assertTrue(self.bot.in_pathing_grid(rally))
        self.assertLess(rally.x, 27)
        self.assertGreaterEqual(rally.distance_to(danger.position), 6.5)

    async def test_route_destructible_uses_live_pathing_on_static_pathable_grid(self):
        director = ArmyDirector(self.bot)
        unit = SimpleNamespace(
            tag=90,
            is_flying=False,
            can_attack_ground=True,
            radius=0.5,
            position=Point2((10, 10)),
        )
        unit.distance_to = lambda other: unit.position.distance_to(getattr(other, "position", other))
        rock = SimpleNamespace(tag=190, radius=1.0, position=Point2((16, 10)))
        destination = Point2((30, 10))
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        self.bot.destructables = [rock]
        self.bot.units.return_value = [unit]
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True
        self.bot._client.query_pathings = AsyncMock(return_value=[4.25, 14.0])

        await director.update_route_destructibles(1)

        # Short 6.25-tile detour is far faster to walk around than shooting a 2000 HP rock
        self.assertIsNone(director.get_route_destructible(unit, destination))
        self.bot._client.query_pathings.assert_awaited_once()
        self.assertEqual(len(self.bot._client.query_pathings.await_args.args[0]), 2)

        # Completely blocked path (after_path <= 0) must clear the rock
        self.bot._client.query_pathings.return_value = [4.25, 0.0]
        await director.update_route_destructibles(9)
        self.assertIs(director.get_route_destructible(unit, destination), rock)

    async def test_route_destructible_ignores_open_and_indirect_routes(self):
        director = ArmyDirector(self.bot)
        unit = SimpleNamespace(
            tag=90,
            is_flying=False,
            can_attack_ground=True,
            radius=0.5,
            position=Point2((10, 10)),
        )
        unit.distance_to = lambda other: unit.position.distance_to(getattr(other, "position", other))
        rock = SimpleNamespace(tag=190, radius=1.0, position=Point2((16, 10)))
        destination = Point2((30, 10))
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        self.bot.destructables = [rock]
        self.bot.units.return_value = [unit]
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True
        self.bot._client.query_pathings = AsyncMock(return_value=[4.25, 7.75])

        await director.update_route_destructibles(1)
        self.assertIsNone(director.get_route_destructible(unit, destination))

        self.bot._client.query_pathings.return_value = [8.0, 11.5]
        await director.update_route_destructibles(9)
        self.assertIsNone(director.get_route_destructible(unit, destination))

    async def test_route_destructible_ignores_off_route_or_inaccessible_rocks(self):
        director = ArmyDirector(self.bot)
        unit = SimpleNamespace(
            tag=90,
            is_flying=False,
            can_attack_ground=True,
            radius=0.5,
            position=Point2((10, 10)),
        )
        unit.distance_to = lambda other: unit.position.distance_to(getattr(other, "position", other))
        destination = Point2((30, 10))
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        self.bot.units.return_value = [unit]
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True
        self.bot._client.query_pathings = AsyncMock(return_value=[1.0, 0.0])

        self.bot.destructables = [SimpleNamespace(tag=190, radius=1.0, position=Point2((16, 15)))]
        await director.update_route_destructibles(1)
        self.bot._client.query_pathings.assert_not_awaited()
        self.assertIsNone(director.get_route_destructible(unit, destination))

        self.bot.destructables = [SimpleNamespace(tag=191, radius=1.0, position=Point2((16, 10)))]
        self.bot.in_pathing_grid.side_effect = lambda point: point.x < 15
        await director.update_route_destructibles(9)
        self.bot._client.query_pathings.assert_not_awaited()
        self.assertIsNone(director.get_route_destructible(unit, destination))

    async def test_route_destructible_selection_expires_when_rock_is_destroyed(self):
        director = ArmyDirector(self.bot)
        unit = SimpleNamespace(
            tag=90,
            is_flying=False,
            can_attack_ground=True,
            radius=0.5,
            position=Point2((10, 10)),
        )
        unit.distance_to = lambda other: unit.position.distance_to(getattr(other, "position", other))
        rock = SimpleNamespace(tag=190, radius=1.0, position=Point2((16, 10)), health=100.0)
        destination = Point2((30, 10))
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        self.bot.destructables = [rock]
        self.bot.units.return_value = [unit]
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True
        self.bot._client.query_pathings = AsyncMock(return_value=[4.25, 50.0])

        await director.update_route_destructibles(1)
        self.assertIs(director.get_route_destructible(unit, destination), rock)
        self.bot.destructables = []
        self.assertIsNone(director.get_route_destructible(unit, destination))

    async def test_squad_attacks_route_destructible_before_moving_to_target(self):
        director = ArmyDirector(self.bot)
        unit = MagicMock(
            tag=91,
            is_flying=False,
            can_attack_ground=True,
            position=Point2((10, 10)),
        )
        rock = SimpleNamespace(tag=191, position=Point2((16, 10)))
        destination = Point2((30, 10))
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats
        self.bot.enemy_units = []
        self.bot.enemy_structures = []
        self.bot.units.side_effect = lambda unit_types: [unit]
        self.bot.destructables = [rock]
        self.bot.in_map_bounds.return_value = True
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        director.get_rally_point = lambda: Point2((10, 10))
        director.get_defense_threats = lambda: []
        director.should_respond_to_defense = lambda _: False
        director.route_destructibles[unit.tag] = (rock.tag, unit.position, destination)

        director.micro_zealots_and_archons()

        unit.attack.assert_called_once_with(rock)

    async def test_squad_engagement_keeps_enemy_priority_over_rock_clearing(self):
        director = ArmyDirector(self.bot)
        unit = MagicMock(
            tag=92,
            is_flying=False,
            can_attack_ground=True,
            position=Point2((10, 10)),
            weapon_cooldown=0,
        )
        rock = SimpleNamespace(tag=192, position=Point2((16, 10)))
        enemy = MagicMock(is_visible=True, is_flying=False)
        destination = Point2((30, 10))
        threats = MagicMock()
        threats.closer_than.return_value = []
        self.bot.threats.return_value = threats
        self.bot.enemy_units = [enemy]
        self.bot.enemy_structures = []
        self.bot.units.side_effect = lambda unit_types: [unit]
        self.bot.destructables = [rock]
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        director.get_rally_point = lambda: Point2((10, 10))
        director.get_defense_threats = lambda: []
        director.should_respond_to_defense = lambda _: False
        director.select_best_target = lambda *args: enemy
        director.route_destructibles[unit.tag] = (rock.tag, unit.position, destination)

        director.micro_zealots_and_archons()

        unit.attack.assert_called_once_with(enemy)

        unit.attack.reset_mock()
        unit.move.reset_mock()
        retreat_point = Point2((8, 8))

        def retreat_unit(_):
            unit.move(retreat_point)
            return True

        director.move_to_retreat = retreat_unit
        director.micro_zealots_and_archons()

        unit.attack.assert_not_called()
        unit.move.assert_called_once_with(retreat_point)

    async def test_safe_unit_order_patch_is_idempotent(self):
        install_safe_unit_order_patch()
        first_func = UnitOrder.from_proto.__func__
        install_safe_unit_order_patch()
        self.assertIs(UnitOrder.from_proto.__func__, first_func)

    async def test_build_interceptors_is_exempt_from_nexus_reserve(self):
        bot = AlphaStarWannabe.__new__(AlphaStarWannabe)
        bot.economy_manager = EconomyManager(bot)
        bot.economy_manager.saving_for_nexus = True
        bot.strategy_manager = SimpleNamespace(timing_attack_supply=140)
        bot.army_director = SimpleNamespace(get_defense_threats=lambda: [])
        bot.minerals = 350
        bot.calculate_cost = MagicMock(return_value=SimpleNamespace(minerals=15))

        with patch.object(BotAI, "can_afford", return_value=True):
            self.assertTrue(bot.can_afford(AbilityId.BUILD_INTERCEPTORS))

    async def test_chrono_boost_targets_warpgate_and_skips_mined_out_nexus(self):
        prod = ProductionManager(self.bot)
        active_nexus = MagicMock(tag=1, energy=60, is_idle=False)
        active_nexus.has_buff.return_value = False
        mined_out_nexus = MagicMock(tag=2, energy=60, is_idle=False)
        mined_out_nexus.has_buff.return_value = False
        warpgate = MagicMock(tag=3, is_powered=True, is_idle=False)
        warpgate.has_buff.return_value = False

        self.bot.supply_workers = 60
        self.bot.townhalls.ready = [active_nexus, mined_out_nexus]
        self.bot.mineral_field.closer_than.side_effect = lambda _r, th: [MagicMock()] if th is active_nexus else []

        def structures(unit_type):
            res = MagicMock()
            res.ready = [warpgate] if unit_type == UnitTypeId.WARPGATE else []
            return res

        self.bot.structures.side_effect = structures

        used = prod.handle_chrono_boost()
        self.assertEqual(used, {1, 2})
        # Active nexus boosts itself (priority 2); mined-out nexus skips itself and boosts warpgate (priority 3)
        active_nexus.assert_called_once_with(AbilityId.EFFECT_CHRONOBOOSTENERGYCOST, active_nexus)
        mined_out_nexus.assert_called_once_with(AbilityId.EFFECT_CHRONOBOOSTENERGYCOST, warpgate)

    async def test_gas_capping_prevents_distribute_workers_refill(self):
        econ = EconomyManager(self.bot)
        nexus = MagicMock(tag=1, ideal_harvesters=16, assigned_harvesters=14)
        self.bot.townhalls.ready = [nexus]
        mineral_patch = MagicMock()
        mineral_fields = MagicMock()
        mineral_fields.__bool__.return_value = True
        mineral_fields.closest_to.return_value = mineral_patch
        mineral_fields.closer_than.return_value = mineral_fields
        self.bot.mineral_field = mineral_fields

        assimilator = MagicMock(tag=50, assigned_harvesters=3, vespene_contents=1000)
        assimilator.distance_to.return_value = 5
        self.bot.gas_buildings.ready = [assimilator]
        self.bot.gas_buildings.closer_than.return_value = [assimilator]
        self.bot.vespene_geyser.closer_than.return_value = []
        self.bot.structures.return_value.ready = [MagicMock()]
        self.bot.already_pending.return_value = 0
        self.bot.vespene = 900
        self.bot.minerals = 100

        probes = [
            MagicMock(tag=10 + i, orders=[SimpleNamespace(target=50)], is_gathering=True, is_idle=False)
            for i in range(3)
        ]
        for i, probe in enumerate(probes):
            probe.distance_to.return_value = float(i + 1)

        workers_mock = MagicMock()
        workers_mock.__iter__.return_value = probes
        workers_mock.closer_than.return_value = probes
        workers_mock.idle = []
        self.bot.workers = workers_mock
        self.bot.distribute_workers = AsyncMock()

        await econ.manage_gas_and_assimilators()
        await econ.manage_worker_distribution(iteration=8)

        self.assertTrue(econ.gas_capping_active)
        # 3 assigned -> target 1 -> 2 probes pulled off gas
        probes[0].gather.assert_called_once_with(mineral_patch)
        probes[1].gather.assert_called_once_with(mineral_patch)
        probes[2].gather.assert_not_called()
        self.bot.distribute_workers.assert_not_awaited()

    async def test_enemy_base_search_complete_tracks_cleared_bases_without_simultaneous_vision(self):
        scout = ScoutManager(self.bot)
        base1_pos = Point2((120, 120))
        base2_pos = Point2((100, 100))
        base1 = MagicMock(tag=1, type_id=UnitTypeId.COMMANDCENTER, position=base1_pos, is_visible=True)
        base2 = MagicMock(tag=2, type_id=UnitTypeId.COMMANDCENTER, position=base2_pos, is_visible=True)
        self.bot.enemy_units = []
        self.bot.enemy_structures = [base1, base2]
        self.bot.is_visible.return_value = False

        scout.update_enemy_ledger()
        self.assertFalse(scout.enemy_base_search_complete)

        # Clear base 1 while base 2 is fogged
        self.bot.enemy_structures = []
        self.bot.is_visible.side_effect = lambda pos: pos == base1_pos
        scout.update_enemy_ledger()
        self.assertFalse(scout.enemy_base_search_complete)

        # Clear base 2 while base 1 is now fogged
        self.bot.is_visible.side_effect = lambda pos: pos == base2_pos
        scout.update_enemy_ledger()
        self.assertTrue(scout.enemy_base_search_complete)

    async def test_micro_sentries_casts_guardian_shield(self):
        director = ArmyDirector(self.bot)
        sentry = MagicMock(tag=1, type_id=UnitTypeId.SENTRY, energy=80, position=Point2((30, 30)))
        sentry.has_buff.return_value = False
        sentry.distance_to.side_effect = lambda other: sentry.position.distance_to(getattr(other, "position", other))

        ally = MagicMock(tag=2, type_id=UnitTypeId.STALKER, position=Point2((32, 30)))
        e1 = MagicMock(tag=10, can_attack_ground=True, position=Point2((36, 30)))
        e2 = MagicMock(tag=11, can_attack_ground=True, position=Point2((37, 30)))

        threats = MagicMock()
        threats.closer_than.return_value = [e1, e2]
        self.bot.threats.return_value = threats
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.GUARDIANSHIELD_GUARDIANSHIELD]])
        self.bot.units.side_effect = lambda unit_types: (
            [sentry] if unit_types == UnitTypeId.SENTRY else [sentry, ally]
        )
        director.get_rally_point = lambda: Point2((20, 20))
        director.get_defense_threats = lambda: []
        director.get_squad_target = lambda: Point2((80, 80))

        await director.micro_sentries()

        sentry.assert_called_once_with(AbilityId.GUARDIANSHIELD_GUARDIANSHIELD)

    async def test_micro_high_templars_storms_densest_cluster_and_avoids_friendly_fire(self):
        director = ArmyDirector(self.bot)
        self.bot.state.upgrades.add(UpgradeId.PSISTORMTECH)
        ht = MagicMock(tag=1, type_id=UnitTypeId.HIGHTEMPLAR, energy=100, orders=[], position=Point2((30, 30)))
        ht.distance_to.side_effect = lambda other: ht.position.distance_to(getattr(other, "position", other))

        # Cluster A (3 enemies tightly grouped) vs outlier B (1 enemy far away)
        enemies = []
        for idx, pos in enumerate([Point2((36, 30)), Point2((37, 30)), Point2((36.5, 31)), Point2((22, 30))]):
            e = MagicMock(tag=10 + idx, position=pos)
            e.has_buff.return_value = False
            e.distance_to.side_effect = lambda other, p=pos: p.distance_to(getattr(other, "position", other))
            enemies.append(e)

        threats = MagicMock()
        threats.__iter__.return_value = enemies
        self.bot.threats.return_value = threats
        self.bot.strategy_manager = SimpleNamespace(target_archons=0, target_high_templars=1)
        self.bot.units.side_effect = lambda unit_types: [ht] if unit_types == UnitTypeId.HIGHTEMPLAR else []
        director.get_rally_point = lambda: Point2((20, 20))
        director.get_squad_center = lambda: Point2((30, 30))
        director.get_defense_threats = lambda: []

        director.micro_high_templars()

        ht.assert_called_once()
        self.assertEqual(ht.call_args.args[0], AbilityId.PSISTORM_PSISTORM)
        self.assertGreater(ht.call_args.args[1].x, 35)

        # Now place 4 friendly units directly inside Cluster A -> storm should be withheld
        ht.reset_mock()
        friendlies = [
            MagicMock(tag=50 + i, position=Point2((36, 30)), distance_to=lambda other: Point2((36, 30)).distance_to(getattr(other, "position", other)))
            for i in range(4)
        ]
        self.bot.units.side_effect = lambda unit_types: [ht] if unit_types == UnitTypeId.HIGHTEMPLAR else friendlies
        director.micro_high_templars()
        self.assertFalse(any(call.args and call.args[0] == AbilityId.PSISTORM_PSISTORM for call in ht.call_args_list))

    async def test_micro_immortals_kites_on_cooldown_instead_of_reattacking(self):
        director = ArmyDirector(self.bot)
        immortal = MagicMock(tag=1, type_id=UnitTypeId.IMMORTAL, weapon_cooldown=10, position=Point2((30, 30)))
        enemy = MagicMock(tag=2, is_visible=True, is_flying=False, can_attack_ground=True, position=Point2((33, 30)))
        enemy.distance_to.return_value = 3.0
        immortal.target_in_range.return_value = True
        immortal.distance_to.return_value = 3.0

        threats = MagicMock()
        threats.filter.return_value = [enemy]
        threats.closer_than.return_value = [enemy]
        self.bot.threats.return_value = threats
        self.bot.enemy_units = [enemy]
        self.bot.enemy_structures = []
        self.bot.units.side_effect = lambda unit_types: [immortal] if unit_types == UnitTypeId.IMMORTAL else []
        self.bot.retreat_point.return_value = Point2((27, 30))
        director.get_rally_point = lambda: Point2((20, 20))
        director.get_defense_threats = lambda: []
        director.get_squad_target = lambda: Point2((80, 80))
        director.select_best_target = lambda *args: enemy

        director.micro_immortals()

        immortal.attack.assert_not_called()
        immortal.move.assert_called_once_with(Point2((27, 30)))

    async def test_evaluate_unit_power_uses_air_upgrades_for_air_units(self):
        director = ArmyDirector(self.bot)
        carrier = MagicMock(type_id=UnitTypeId.CARRIER, health=300, shield=150, can_attack_ground=True, can_attack_air=True)
        self.bot.state.upgrades = set()
        base_power = director.evaluate_unit_power(carrier, is_enemy=False)

        self.bot.state.upgrades = {UpgradeId.PROTOSSGROUNDWEAPONSLEVEL3}
        with_ground_upg = director.evaluate_unit_power(carrier, is_enemy=False)
        self.assertEqual(with_ground_upg, base_power)

        self.bot.state.upgrades = {UpgradeId.PROTOSSAIRWEAPONSLEVEL1}
        with_air_upg = director.evaluate_unit_power(carrier, is_enemy=False)
        self.assertGreater(with_air_upg, base_power)

    async def test_retreating_defender_still_defends_base(self):
        director = ArmyDirector(self.bot)
        director.retreating = True
        director.base_defense_active = True
        unit = MagicMock(tag=1, type_id=UnitTypeId.STALKER, weapon_cooldown=0)
        threat = MagicMock(tag=2, is_visible=True)
        director.defense_squad_tags = {1}
        director.get_defense_threats = lambda: [threat]
        director.should_respond_to_defense = lambda _t: False
        director.issue_defense_order = MagicMock()

        handled = director.move_to_retreat(unit)

        self.assertTrue(handled)
        director.issue_defense_order.assert_called_once()
        unit.move.assert_not_called()

    async def test_ladder_tester_fallback_updates_seed_and_replay_name(self):
        def fake_maps_get(name):
            if name == "MissingMapLE":
                raise KeyError(name)
            return object()

        with (
            patch("bot.ladder_tester.maps.get", side_effect=fake_maps_get),
            patch("bot.ladder_tester.run_game", return_value="Victory") as run_game,
        ):
            results = run_ladder_regression_matrix(
                maps_list=["MissingMapLE"],
                races=[Race.Terran],
                difficulties=[Difficulty.VeryHard],
            )

        expected_seed = zlib.crc32(b"HonorgroundsLE|Terran|VeryHard") & 0x7FFFFFFF
        self.assertEqual(run_game.call_args.kwargs["random_seed"], expected_seed)
        self.assertIn("HonorgroundsLE", run_game.call_args.kwargs["save_replay_as"])
        self.assertEqual(results[0]["map"], "HonorgroundsLE (Fallback)")

    async def test_dodge_hazards_moves_and_blinks_out_of_corrosive_bile(self):
        director = ArmyDirector(self.bot)
        bile = SimpleNamespace(id=EffectId.RAVAGERCORROSIVEBILECP, positions=[Point2((30, 30))])
        self.bot.state.effects = [bile]
        self.bot.enemy_units = []
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True

        stalker = MagicMock(tag=1, type_id=UnitTypeId.STALKER, is_flying=False, position=Point2((30.5, 30)))
        self.assertTrue(director.dodge_hazards(stalker, can_blink=True))
        stalker.assert_called_once()
        self.assertEqual(stalker.call_args.args[0], AbilityId.EFFECT_BLINK_STALKER)
        self.assertGreater(stalker.call_args.args[1].distance_to(Point2((30, 30))), 2.5)

        stalker.reset_mock()
        self.assertTrue(director.dodge_hazards(stalker, can_blink=False))
        stalker.move.assert_called_once()

    async def test_micro_high_templars_casts_feedback_on_high_energy_caster(self):
        director = ArmyDirector(self.bot)
        self.bot.state.upgrades = set()
        self.bot.state.effects = []
        self.bot.enemy_units = []
        ht = MagicMock(tag=1, type_id=UnitTypeId.HIGHTEMPLAR, energy=75, orders=[], position=Point2((30, 30)))
        ht.distance_to.side_effect = lambda other: ht.position.distance_to(getattr(other, "position", other))

        medivac = MagicMock(tag=20, type_id=UnitTypeId.MEDIVAC, energy=120, is_visible=True, position=Point2((36, 30)))
        low_medivac = MagicMock(tag=21, type_id=UnitTypeId.MEDIVAC, energy=30, is_visible=True, position=Point2((35, 30)))
        threats = MagicMock()
        threats.__iter__.return_value = [low_medivac, medivac]
        self.bot.threats.return_value = threats
        self.bot.strategy_manager = SimpleNamespace(target_archons=0, target_high_templars=1)
        self.bot.units.side_effect = lambda unit_types: [ht] if unit_types == UnitTypeId.HIGHTEMPLAR else []
        director.get_rally_point = lambda: Point2((20, 20))
        director.get_squad_center = lambda: Point2((30, 30))
        director.get_defense_threats = lambda: []

        director.micro_high_templars()

        ht.assert_called_once_with(AbilityId.FEEDBACK_FEEDBACK, medivac)

    async def test_micro_sentries_casts_force_field_and_hallucinated_phoenix(self):
        director = ArmyDirector(self.bot)
        self.bot.state.effects = []
        self.bot.enemy_units = []
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True

        sentry = MagicMock(tag=1, type_id=UnitTypeId.SENTRY, energy=80, position=Point2((30, 30)))
        sentry.has_buff.return_value = False
        sentry.distance_to.side_effect = lambda other: sentry.position.distance_to(getattr(other, "position", other))

        # 3 ground enemies -> Force Field
        lings = [
            MagicMock(tag=10 + i, is_flying=False, is_massive=False, can_attack_ground=True, position=Point2((36 + i * 0.5, 30)))
            for i in range(3)
        ]
        threats = MagicMock()
        threats.closer_than.return_value = lings
        self.bot.threats.return_value = threats
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.FORCEFIELD_FORCEFIELD]])
        self.bot.units.side_effect = lambda unit_types: [sentry] if unit_types == UnitTypeId.SENTRY else []
        director.get_rally_point = lambda: Point2((20, 20))
        director.get_defense_threats = lambda: []
        director.get_squad_target = lambda: Point2((80, 80))

        await director.micro_sentries()
        sentry.assert_called_once()
        self.assertEqual(sentry.call_args.args[0], AbilityId.FORCEFIELD_FORCEFIELD)

        # Safe with no threats -> Hallucinated Phoenix
        sentry.reset_mock()
        threats.closer_than.return_value = []
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.HALLUCINATION_PHOENIX]])
        await director.micro_sentries()
        sentry.assert_called_once_with(AbilityId.HALLUCINATION_PHOENIX)

    async def test_scout_micro_hallucinated_phoenix_sweeps_enemy_locations(self):
        scout = ScoutManager(self.bot)
        self.bot.time = 0.0
        self.bot.enemy_start_locations = [Point2((120, 120))]
        self.bot.expansion_locations_list = [Point2((100, 100))]
        phoenix = MagicMock(tag=99, is_hallucination=True, position=Point2((30, 30)))
        phoenix.distance_to.return_value = 50.0
        self.bot.units.side_effect = lambda unit_type: [phoenix] if unit_type == UnitTypeId.PHOENIX else []

        scout.micro_hallucinated_phoenixes()
        phoenix.move.assert_called_once_with(Point2((120, 120)))

    async def test_dynamic_supply_buffer_scales_with_production(self):
        prod = ProductionManager(self.bot)
        self.bot.townhalls.ready.amount = 3

        def structures(unit_type):
            res = MagicMock()
            if unit_type == {UnitTypeId.GATEWAY, UnitTypeId.WARPGATE}:
                res.amount = 6
            elif unit_type == UnitTypeId.ROBOTICSFACILITY:
                res.amount = 2
            elif unit_type == UnitTypeId.STARGATE:
                res.amount = 1
            else:
                res.amount = 0
            return res

        self.bot.structures.side_effect = structures
        supply_buf, pylon_buf = prod.calculate_supply_buffer()
        # 6*2 + 2*3 + 1*4 + 3 = 25 -> clamped to 24, 3 parallel pylons
        self.assertEqual(supply_buf, 24)
        self.assertEqual(pylon_buf, 3)

    async def test_dual_forge_researches_distinct_upgrades(self):
        prod = ProductionManager(self.bot)
        f1 = MagicMock(tag=1, is_powered=True)
        f2 = MagicMock(tag=2, is_powered=True)
        self.bot.state.upgrades = set()
        self.bot.already_pending.return_value = 0
        self.bot.already_pending_upgrade.return_value = 0
        self.bot.townhalls.ready = []
        self.bot.can_afford.return_value = True
        self.bot.strategy_manager = SimpleNamespace(target_tempests=0, target_carriers=0, target_voidrays=0, threat_heavy_air=False)

        def structures(unit_type):
            res = MagicMock()
            res.ready = MagicMock()
            res.ready.idle = [f1, f2] if unit_type == UnitTypeId.FORGE else []
            res.ready.__bool__.return_value = False
            return res

        self.bot.structures.side_effect = structures
        await prod.research_upgrades()

        f1.research.assert_called_once_with(UpgradeId.PROTOSSGROUNDWEAPONSLEVEL1)
        f2.research.assert_called_once_with(UpgradeId.PROTOSSGROUNDARMORSLEVEL1)

    async def test_replay_analyzer_summarizes_records(self):
        records = [
            {"bot_race": "Prot", "enemy_race": "Terr", "result": "Win", "duration_s": 600.0, "bot_apm": 500.0},
            {"bot_race": "Prot", "enemy_race": "Terr", "result": "Loss", "duration_s": 1200.0, "bot_apm": 900.0},
        ]
        summary = summarize_replays(records)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["wins"], 1)
        self.assertEqual(summary["losses"], 1)
        self.assertAlmostEqual(summary["win_rate"], 50.0)
        self.assertAlmostEqual(summary["avg_bot_apm"], 700.0)

    async def test_expansion_under_heavy_attack_cancels_active_attack(self):
        director = ArmyDirector(self.bot)
        director.attacking = True
        director.attack_squad_tags = {101, 102, 103}
        self.bot.supply_army = 30
        self.bot.supply_used = 80
        main = MagicMock(position=Point2((20, 20)))
        expansion = MagicMock(position=Point2((80, 80)))
        main.distance_to.side_effect = lambda o: main.position.distance_to(getattr(o, "position", o))
        expansion.distance_to.side_effect = lambda o: expansion.position.distance_to(getattr(o, "position", o))
        self.bot.townhalls = [main, expansion]
        director.get_rally_point = lambda: self.bot.start_location

        units = [
            MagicMock(tag=tag, type_id=UnitTypeId.STALKER, position=Point2((110, 110)))
            for tag in director.attack_squad_tags
        ]
        for u in units:
            u.distance_to.side_effect = lambda o, p=u.position: p.distance_to(getattr(o, "position", o))
        collection = MagicMock()
        collection.__iter__.return_value = units
        collection.__len__.return_value = len(units)
        collection.center = Point2((110, 110))
        collection.filter.side_effect = lambda pred: [u for u in units if pred(u)]
        collection.closer_than.return_value = []
        self.bot.units.return_value = collection

        # 3 Marines attacking the EXPANSION (far from main) must recall the army
        marines = []
        for idx in range(3):
            m = MagicMock(
                tag=900 + idx,
                type_id=UnitTypeId.MARINE,
                position=Point2((84 + idx, 80)),
                is_flying=False,
                can_attack_ground=True,
            )
            m.distance_to.side_effect = lambda o, p=m.position: p.distance_to(getattr(o, "position", o))
            marines.append(m)
        director.get_defense_threats = lambda: marines

        director.update_attack_state()

        self.assertFalse(director.attacking)
        self.assertFalse(director.attack_squad_tags)

    async def test_assign_defense_squad_scales_beyond_four_for_heavy_attack(self):
        director = ArmyDirector(self.bot)
        director.attacking = True
        director.defense_threat_is_severe = True
        director.current_defense_threats = [MagicMock() for _ in range(6)]
        combat_units = [
            MagicMock(tag=tag, position=Point2((40, 40)), distance_to=lambda _p: 10.0)
            for tag in range(1, 9)
        ]
        director.attack_squad_tags = {u.tag for u in combat_units}
        self.bot.units.return_value = combat_units

        director.assign_defense_squad([Point2((50, 50))])

        self.assertEqual(len(director.defense_squad_tags), 8)

    async def test_try_mass_recall_recalls_distant_army_to_threatened_base(self):
        director = ArmyDirector(self.bot)
        director.base_defense_active = True
        director.defense_threat_is_severe = True
        expansion = MagicMock(tag=1, energy=60, position=Point2((50, 50)))
        expansion.distance_to.side_effect = lambda o: expansion.position.distance_to(getattr(o, "position", o))
        townhalls_mock = MagicMock()
        townhalls_mock.__iter__.return_value = [expansion]
        townhalls_mock.ready = [expansion]
        self.bot.townhalls = townhalls_mock

        marines = []
        for idx in range(4):
            m = MagicMock(tag=800 + idx, type_id=UnitTypeId.MARINE, position=Point2((55, 50)), can_attack_ground=True)
            m.distance_to.side_effect = lambda o, p=m.position: p.distance_to(getattr(o, "position", o))
            marines.append(m)
        director.get_defense_threats = lambda: marines

        far_units = []
        for idx in range(4):
            u = MagicMock(tag=100 + idx, type_id=UnitTypeId.STALKER, position=Point2((110, 110)))
            u.distance_to.side_effect = lambda o, p=u.position: p.distance_to(getattr(o, "position", o))
            far_units.append(u)
        self.bot.units.return_value = far_units
        self.bot.get_available_abilities = AsyncMock(return_value=[[AbilityId.EFFECT_MASSRECALL_NEXUS]])

        await director.try_mass_recall_to_defense()

        expansion.assert_called_once_with(AbilityId.EFFECT_MASSRECALL_NEXUS, Point2((110.0, 110.0)))

    async def test_get_warp_target_prefers_pylon_near_threatened_base_during_defense(self):
        prod = ProductionManager(self.bot)
        defense_pylon = MagicMock(position=Point2((25, 25)))
        forward_pylon = MagicMock(position=Point2((95, 95)))
        pylons = MagicMock()
        pylons.__bool__.return_value = True
        pylons.closer_than.return_value = pylons
        pylons.closest_to.side_effect = lambda pos: defense_pylon if pos.x < 50 else forward_pylon

        def structures(unit_type):
            res = MagicMock()
            res.ready = pylons if unit_type == UnitTypeId.PYLON else MagicMock()
            return res

        self.bot.structures.side_effect = structures
        self.bot.units.return_value = MagicMock(__bool__=lambda _s: False)
        self.bot.army_director = SimpleNamespace(
            attacking=True,
            base_defense_active=True,
            threatened_base_position=Point2((22, 22)),
            defense_target=Point2((22, 22)),
        )

        self.assertEqual(prod.get_warp_target(), Point2((25, 25)))

    async def test_townhall_taking_fogged_damage_triggers_severe_defense(self):
        director = ArmyDirector(self.bot)
        nexus = SimpleNamespace(tag=1, position=Point2((50, 50)), health=1000, shield=1000)
        self.bot.townhalls = [nexus]
        self.bot.workers = []
        self.bot.enemy_structures = []
        self.bot.units.return_value = [
            MagicMock(tag=10 + i, position=Point2((60, 60)), distance_to=lambda _p: 10.0)
            for i in range(6)
        ]
        threats = MagicMock()
        threats.__iter__.return_value = []
        self.bot.threats.return_value = threats

        director.update_defense_state()
        self.assertFalse(director.defense_threat_is_severe)

        # Simulate fogged siege tank / liberator hitting the Nexus
        nexus.shield = 950
        director.update_defense_state()

        self.assertTrue(director.base_defense_active)
        self.assertTrue(director.defense_threat_is_severe)
        self.assertEqual(len(director.defense_squad_tags), 6)

    async def test_route_destructible_skipped_during_base_defense_and_for_walkable_detours(self):
        director = ArmyDirector(self.bot)
        unit = SimpleNamespace(
            tag=90,
            is_flying=False,
            can_attack_ground=True,
            radius=0.5,
            position=Point2((10, 10)),
        )
        unit.distance_to = lambda other: unit.position.distance_to(getattr(other, "position", other))
        rock = SimpleNamespace(tag=190, radius=1.0, position=Point2((16, 10)), health=2000.0)
        destination = Point2((30, 10))
        director.attacking = True
        director.attack_squad_tags = {unit.tag}
        director.get_squad_target = lambda: destination
        self.bot.destructables = [rock]
        self.bot.units.return_value = [unit]
        self.bot.in_map_bounds.return_value = True
        self.bot.in_pathing_grid.return_value = True
        # 25-tile detour (~7s walk) vs 2000 HP rock (~143s break for 1 unit) -> go around
        self.bot._client.query_pathings = AsyncMock(return_value=[4.25, 32.75])

        await director.update_route_destructibles(1)
        self.assertIsNone(director.get_route_destructible(unit, destination))

        # Even if hard-blocked, never stop for rocks while defending a base
        director.base_defense_active = True
        self.bot._client.query_pathings.return_value = [4.25, 0.0]
        await director.update_route_destructibles(9)
        self.assertIsNone(director.get_route_destructible(unit, destination))


if __name__ == "__main__":
    unittest.main()
