import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import identity


class IdentityTests(unittest.TestCase):
    def test_project_id_preserves_phase_tower_and_location(self):
        base = identity.canonical_project_id("Maya Bay Residences", "Selangor")
        located = identity.canonical_project_id("Maya Bay Residences @ Gamuda Cove", "Selangor")
        self.assertNotEqual(base, located)
        tower1 = identity.canonical_project_id("Residence A Tower 1", "Selangor")
        tower2 = identity.canonical_project_id("Residence A Tower 2", "Selangor")
        self.assertNotEqual(tower1, tower2)
        phase1 = identity.canonical_project_id("Project X Phase 1", "Selangor")
        phase2 = identity.canonical_project_id("Project X Phase 2", "Selangor")
        self.assertNotEqual(phase1, phase2)

    def test_same_name_in_two_states_does_not_merge(self):
        kl = identity.canonical_project_id("Central Residences", "Kuala_Lumpur")
        sel = identity.canonical_project_id("Central Residences", "Selangor")
        self.assertNotEqual(kl, sel)

    def test_unit_fingerprint_is_conservative(self):
        project = identity.canonical_project_id("Test Project", "Selangor")
        a = identity.canonical_unit_id(project, 3, 2, 1000, 600_000)
        b = identity.canonical_unit_id(project, 3, 2, 1000, 600_400)  # same RM1k bucket
        c = identity.canonical_unit_id(project, 3, 2, 1000, 650_000)
        d = identity.canonical_unit_id(project, 2, 2, 1000, 600_000)
        e = identity.canonical_unit_id(project, 3, 2, 1100, 600_000)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertNotEqual(a, d)
        self.assertNotEqual(a, e)

    def test_ids_are_stable_and_serialisable(self):
        project = identity.canonical_project_id("Some @ Place (Phase 2)", "Kuala_Lumpur")
        first = identity.canonical_unit_id(project, 3, 2, 1000, 500_000)
        second = identity.canonical_unit_id(project, 3, 2, 1000, 500_001)
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("unit-"))


if __name__ == "__main__":
    unittest.main()
