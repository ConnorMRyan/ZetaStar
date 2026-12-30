from __future__ import annotations

import unittest
from unittest.mock import MagicMock, AsyncMock

from sc2.data import Race
from sc2.ids.unit_typeid import UnitTypeId
from sc2.ids.upgrade_id import UpgradeId
from sc2.ids.ability_id import AbilityId
from sc2.position import Point2

from bot.economy_manager import EconomyManager
from bot.production_manager import ProductionManager
from bot.scout_manager import ScoutManager
from bot.strategy_manager import StrategyManager
from bot.army_director import ArmyDirector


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

    async def test_army_director_attacking_squad_and_supply(self):
        director = ArmyDirector(self.bot)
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
        self.assertEqual(len(director.attack_squad_tags), 4)

        # Test retreat check using calculate_supply_cost without crash
        director.update_attack_state()
        self.assertTrue(director.attacking)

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
        self.bot.units.return_value = [ht1, ht2]
        self.bot.state.upgrades.add(UpgradeId.PSISTORMTECH)

        director.micro_high_templars()
        ht1.assert_called_with(AbilityId.MORPH_ARCHON, target=ht2)
        ht2.assert_called_with(AbilityId.MORPH_ARCHON, target=ht1)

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


if __name__ == "__main__":
    unittest.main()
