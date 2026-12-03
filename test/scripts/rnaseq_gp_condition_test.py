"""Tests for lib/scripts/rnaseq/gp_condition_test.py (the B-GREAT style cluster test).

Needs NumPy, SciPy and pandas only. Cluster values are simulated directly.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# As in gp_condition_test.py: one thread for many tiny fits (must be set before NumPy loads).
for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(variable, "1")

import numpy as np
import pandas as pd
from scipy.optimize import approx_fprime
from scipy.stats import multivariate_normal

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "lib/scripts/rnaseq/gp_condition_test.py"
spec = importlib.util.spec_from_file_location("gp_condition_test", SCRIPT)
gp_test = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gp_test)

TIMES = np.repeat([0.0, 6.0, 24.0], 6)
IS_TEST = np.tile([False] * 3 + [True] * 3, 3)
BLOCKS = np.full(len(TIMES), "all")


def full_log_likelihood(times, labels, values, treatment_start, parameters):
    """The Gaussian likelihood of every point, from the full covariance matrix (no grouping)."""
    lengthscale, signal, effect_lengthscale, effect_variance, noise = parameters
    covariance = (gp_test.rbf(times, times, lengthscale, signal)
                  + np.outer(labels, labels) * gp_test.effect_kernel(times, times, effect_lengthscale, effect_variance,
                                                                       treatment_start)
                  + noise * np.eye(len(times)))
    return multivariate_normal(np.zeros(len(times)), covariance, allow_singular=False).logpdf(values)


def simulate(effect=0.0, gap=0.0, treatment_start=None, times=TIMES, is_test=IS_TEST, noise=0.3, seed=0):
    """Cluster values: a shared rise over time, plus `effect` for treated samples after the treatment
    (growing linearly to the last time) and a constant `gap` between conditions at every time."""
    rng = np.random.default_rng(seed)
    shared = np.sin(times / times.max() * np.pi)
    start = times.min() if treatment_start is None else treatment_start
    growth = np.clip((times - start) / (times.max() - start), 0, 1)
    return shared + is_test * (effect * growth + gap) + rng.normal(0, noise, len(times))


class LikelihoodTest(unittest.TestCase):
    def test_grouped_likelihood_equals_the_full_likelihood_in_both_timing_modes(self):
        values = simulate(effect=1.0, seed=1)
        for treatment_start in (None, 6.0, 3.0, 0.0):
            labels = gp_test.effective_labels(IS_TEST, TIMES, treatment_start)
            fit = gp_test.ShiftFit(TIMES, labels, values, treatment_start, 9.0)
            for parameters in ([5.0, 0.8, 12.0, 0.4, 0.3], [30.0, 2.0, 9.0, 1.5, 0.1]):
                with self.subTest(treatment_start=treatment_start, parameters=parameters):
                    self.assertAlmostEqual(-fit.negative_log_likelihood(*parameters),
                                           full_log_likelihood(TIMES, labels, values, treatment_start, parameters), places=6)

    def test_the_gradient_matches_finite_differences(self):
        values = simulate(effect=1.0, seed=2)
        for treatment_start in (None, 6.0):
            fit = gp_test.ShiftFit(TIMES, gp_test.effective_labels(IS_TEST, TIMES, treatment_start), values,
                                   treatment_start, 9.0)
            point = np.log([7.0, 0.9, 15.0, 0.5, 0.2])
            numeric = approx_fprime(point, lambda log: fit.objective(log)[0], 1e-6)
            np.testing.assert_allclose(fit.objective(point)[1], numeric, atol=1e-4)

    def test_without_an_effect_variance_m1_is_m0(self):
        values = simulate(seed=3)
        null = gp_test.Fit(TIMES, values, 9.0).optimize()
        fit = gp_test.ShiftFit(TIMES, gp_test.effective_labels(IS_TEST, TIMES, None), values, None, 9.0)
        m0 = (null.lengthscale, null.signal_variance, 9.0, gp_test.VARIANCE_BOUNDS[0], null.noise_variance)
        self.assertAlmostEqual(-fit.negative_log_likelihood(*m0), null.parameters()["log_likelihood"], places=4)
        self.assertGreaterEqual(fit.optimize().log_likelihood, null.parameters()["log_likelihood"] - 1e-6)


class TimingTest(unittest.TestCase):
    def test_a_pinned_effect_is_zero_at_and_before_the_treatment(self):
        values = simulate(effect=2.0, treatment_start=6.0, seed=4)
        fit = gp_test.ShiftFit(TIMES, gp_test.effective_labels(IS_TEST, TIMES, 6.0), values, 6.0, 9.0).optimize()
        grid = np.linspace(0, 24, 49)
        curves = fit.predict(grid)
        before = grid <= 6.0
        np.testing.assert_allclose(curves["difference"][0][before], 0.0, atol=1e-10)
        np.testing.assert_allclose(curves["difference"][1][before], 0.0, atol=1e-6)
        np.testing.assert_allclose(curves["test"][0][before], curves["reference"][0][before], atol=1e-10)
        self.assertGreater(curves["difference"][0][-1], 1.0)

    def test_samples_count_as_treated_only_after_the_treatment(self):
        labels = gp_test.effective_labels(IS_TEST, TIMES, 6.0)
        self.assertEqual(labels.sum(), 3)
        self.assertTrue((TIMES[labels == 1] == 24).all())
        self.assertEqual(gp_test.effective_labels(IS_TEST, TIMES, None).sum(), 9)

    def test_a_treatment_time_outside_the_series_is_refused(self):
        for start, fragment in ((24.0, "before the last"), (30.0, "before the last"), (-1.0, "at or after the first")):
            with self.assertRaisesRegex(ValueError, fragment):
                gp_test.check_timing(TIMES, IS_TEST, start)
        gp_test.check_timing(TIMES, IS_TEST, 0.0)
        gp_test.check_timing(TIMES, IS_TEST, None)

    def test_the_gap_before_treatment_is_reported(self):
        values = np.where(IS_TEST, 1.0, 0.0) + (TIMES > 6) * 5
        self.assertAlmostEqual(gp_test.pre_treatment_gap(values, IS_TEST, TIMES, 6.0), 1.0)
        self.assertTrue(np.isnan(gp_test.pre_treatment_gap(values, IS_TEST, TIMES, None)))


class RelabelingTest(unittest.TestCase):
    def test_with_a_treatment_time_only_later_samples_are_relabeled_and_all_ways_are_used(self):
        masks, exact, total = gp_test.relabelings(IS_TEST, TIMES, BLOCKS, 6.0, 999)
        self.assertTrue(exact)
        self.assertEqual(total, 20)
        self.assertEqual(len({mask.tobytes() for mask in masks}), 20)
        for mask in masks:
            np.testing.assert_array_equal(mask[TIMES <= 6], IS_TEST[TIMES <= 6])
            self.assertEqual(mask[TIMES == 24].sum(), 3)
        self.assertTrue(any(np.array_equal(mask, IS_TEST) for mask in masks))

    def test_from_the_start_every_time_point_is_relabeled(self):
        masks, exact, total = gp_test.relabelings(IS_TEST, TIMES, BLOCKS, None, 999)
        self.assertFalse(exact)
        self.assertEqual((total, len(masks)), (8000, 999))
        for time in (0.0, 6.0, 24.0):
            self.assertTrue(all(mask[TIMES == time].sum() == 3 for mask in masks))
            self.assertTrue(any(not np.array_equal(mask[TIMES == time], IS_TEST[TIMES == time]) for mask in masks))
        again, _, _ = gp_test.relabelings(IS_TEST, TIMES, BLOCKS, None, 999)
        self.assertTrue(all(np.array_equal(a, b) for a, b in zip(masks, again)))

    def test_labels_move_only_within_a_block(self):
        blocks = np.tile(["a", "b", "a", "b", "a", "b"], 3)
        masks, exact, total = gp_test.relabelings(IS_TEST, TIMES, blocks, 6.0, 999)
        # At 24 h each block holds 3 samples: control/treated counts (2,1) and (1,2): 3 * 3 ways.
        self.assertEqual((total, exact), (9, True))
        for mask in masks:
            for block in ("a", "b"):
                here = (TIMES == 24) & (blocks == block)
                self.assertEqual(mask[here].sum(), IS_TEST[here].sum())

    def test_p_values(self):
        self.assertEqual(gp_test.permutation_p(2.0, [2.0, 1.0, 0.5, 3.0], exact=True), 0.5)
        self.assertEqual(gp_test.permutation_p(2.0, [1.0, 0.5, 3.0], exact=False), 0.5)
        self.assertEqual(gp_test.permutation_p(9.0, [1.0] * 99, exact=False), 0.01)


class SymmetryTest(unittest.TestCase):
    """Which condition is the reference must not change the score, the p-value or the curves."""

    def test_labels_are_plus_and_minus_one_half_after_the_treatment(self):
        np.testing.assert_array_equal(gp_test.model_labels(IS_TEST, TIMES, None), np.where(IS_TEST, 0.5, -0.5))
        labels = gp_test.model_labels(IS_TEST, TIMES, 6.0)
        np.testing.assert_array_equal(labels[TIMES <= 6], 0.0)
        np.testing.assert_array_equal(labels[TIMES > 6], np.where(IS_TEST[TIMES > 6], 0.5, -0.5))

    def test_swapping_the_labels_gives_the_same_fit(self):
        values = simulate(effect=1.5, seed=21)
        for treatment_start in (None, 6.0):
            with self.subTest(treatment_start=treatment_start):
                fits = [gp_test.ShiftFit(TIMES, gp_test.model_labels(labels, TIMES, treatment_start), values,
                                         treatment_start, 9.0).optimize() for labels in (IS_TEST, ~IS_TEST)]
                self.assertAlmostEqual(fits[0].log_likelihood, fits[1].log_likelihood, places=6)
                grid = np.linspace(0, 24, 25)
                curves, swapped = fits[0].predict(grid), fits[1].predict(grid)
                np.testing.assert_allclose(curves["test"][0], swapped["reference"][0], atol=1e-5)
                np.testing.assert_allclose(curves["difference"][0], -swapped["difference"][0], atol=1e-5)

    def test_the_curves_are_half_the_difference_either_side_of_the_average(self):
        values = simulate(effect=2.0, treatment_start=6.0, seed=22)
        fit = gp_test.ShiftFit(TIMES, gp_test.model_labels(IS_TEST, TIMES, 6.0), values, 6.0, 9.0).optimize()
        curves = fit.predict(np.linspace(0, 24, 49))
        np.testing.assert_allclose(curves["test"][0] - curves["reference"][0], curves["difference"][0], atol=1e-10)
        self.assertGreater(curves["difference"][0][-1], 1.0)

    def run_both_ways(self, design, treatment_start, permutations, times=TIMES, is_test=IS_TEST, units=None):
        """test_all with control as the reference, then with the names swapped; returns both tests tables."""
        genes ={f"g{gene}": 8 + simulate(effect=1.5 if gene < 10 else 0.0, times=times, is_test=is_test, seed=gene)
                 for gene in range(20)}
        vst = pd.DataFrame(genes, index=[f"s{index}" for index in range(len(times))]).T
        samples = pd.DataFrame({"condition": np.where(is_test, "treated", "control"), "time": times.astype(int).astype(str),
                                "block": "all", "unit": units if units is not None else vst.columns},
                               index=vst.columns)
        clusters = pd.DataFrame({"gene_id": list(genes), "cluster": [1 if gene < 10 else 2 for gene in range(20)]})
        levels = [str(int(time)) for time in np.unique(times)]
        results = []
        for reference, test in (("control", "treated"), ("treated", "control")):
            manifest = {"contrast": {"reference_level": reference, "test_level": test}, "parameters": {"alpha": 0.05},
                        "time": {"levels": levels, "numeric_values": [float(level) for level in levels]},
                        "sampling": {"design": design}}
            results.append(gp_test.test_all(manifest, clusters, vst, samples, treatment_start, permutations))
        return results

    def assert_same_tests(self, results):
        first, second = (result[4] for result in results)
        for column in ("log_bf", "p_value", "q_value", "significant", "diverges_at"):
            np.testing.assert_allclose(first[column].astype(float), second[column].astype(float), atol=1e-6,
                                       err_msg=column)
        first_curves, second_curves = (result[1] for result in results)
        for condition in ("control", "treated"):
            np.testing.assert_allclose(first_curves.loc[first_curves["condition"] == condition, "mean"],
                                       second_curves.loc[second_curves["condition"] == condition, "mean"], atol=1e-5)

    def test_swapping_the_reference_changes_nothing_with_every_relabeling(self):
        # After 6 h only the 24 h samples are shuffled (20 ways); after 0 h, the 6 and 24 h ones (400 ways).
        for treatment_start in (6.0, 0.0):
            with self.subTest(treatment_start=treatment_start):
                results = self.run_both_ways("independent", treatment_start, 999)
                self.assertTrue(all(result[5]["test"]["exact"] for result in results))
                self.assert_same_tests(results)

    def test_swapping_the_reference_changes_nothing_with_random_relabelings(self):
        results = self.run_both_ways("independent", None, 99)
        self.assertFalse(results[0][5]["test"]["exact"])
        self.assert_same_tests(results)

    def test_swapping_the_reference_changes_nothing_with_repeated_sampling(self):
        times = np.repeat([0.0, 6.0, 24.0], 6)
        is_test = np.tile([False] * 3 + [True] * 3, 3)
        units = np.tile([f"{'treated' if index >= 3 else 'control'}_{index % 3}" for index in range(6)], 3)
        results = self.run_both_ways("repeated", None, 999, times, is_test, units)
        self.assert_same_tests(results)
        self.assertEqual(results[0][5]["test"]["min_possible_p"], 2 / 20)

    def test_an_uneven_split_has_no_mirror(self):
        is_test = np.tile([False] * 2 + [True] * 4, 3)
        test = self.run_both_ways("independent", 6.0, 999, is_test=is_test)[0][5]["test"]
        self.assertTrue(test["exact"])
        self.assertFalse(test["mirror_ties"])
        self.assertEqual(test["min_possible_p"], 1 / 15)


class CalibrationTest(unittest.TestCase):
    """The test finds real differences and is not fooled by noise."""
    TIMES4 = np.repeat([0.0, 6.0, 12.0, 24.0], 6)
    IS_TEST4 = np.tile([False] * 3 + [True] * 3, 4)

    def p_value(self, values, treatment_start, count=49):
        masks, exact, _ = gp_test.relabelings(self.IS_TEST4, self.TIMES4, np.full(24, "all"), treatment_start, count)
        grid = np.linspace(0, 24, 25)
        return gp_test.test_cluster(values, self.TIMES4, self.IS_TEST4, treatment_start, masks, exact, grid)

    def test_no_difference_gives_spread_out_p_values(self):
        p = [self.p_value(simulate(times=self.TIMES4, is_test=self.IS_TEST4, seed=seed), 6.0)["p_value"]
             for seed in range(24)]
        self.assertGreater(np.mean(p), 0.3)
        self.assertLessEqual(np.mean(np.array(p) <= 0.1), 0.25)

    def test_a_response_after_the_treatment_is_found(self):
        values = simulate(effect=2.0, treatment_start=6.0, times=self.TIMES4, is_test=self.IS_TEST4, seed=7)
        result = self.p_value(values, 6.0)
        self.assertEqual(result["p_value"], 0.02)  # the smallest possible with 49 relabelings
        self.assertGreater(result["log_bf"], 2)

    def test_from_the_start_a_gap_present_at_the_first_sample_is_found(self):
        values = simulate(gap=1.5, times=self.TIMES4, is_test=self.IS_TEST4, seed=8)
        self.assertEqual(self.p_value(values, None)["p_value"], 0.02)


TIMES4 = np.repeat([0.0, 6.0, 12.0, 24.0], 8)
IS_TEST4 = np.tile([False] * 4 + [True] * 4, 4)
# Four cultures per condition, each sampled once at every time point.
CULTURES4 = np.tile([f"{'treated' if index >= 4 else 'control'}_{index % 4 + 1}" for index in range(8)], 4)


def full_matrix_log_likelihood(fit, parameters):
    covariance, _ = fit.parts(fit.unpack(parameters))
    return multivariate_normal(np.zeros(len(fit.x)), covariance).logpdf(fit.values)


def with_culture_effects(seed, culture_sd=1.0, noise=0.3, times=TIMES4, cultures=CULTURES4):
    """No treatment effect at all, but each culture has its own offset at every time point."""
    rng = np.random.default_rng(seed)
    names = np.unique(cultures)
    offset = dict(zip(names, rng.normal(0, culture_sd, len(names))))
    return np.sin(times / times.max() * np.pi) + np.array([offset[name] for name in cultures]) + rng.normal(0, noise, len(times))


class RepeatedSamplingModelTest(unittest.TestCase):
    """FullFit: the models with a per-culture offset, for repeated sampling."""

    def test_the_likelihood_is_the_gaussian_likelihood_of_all_samples(self):
        values = with_culture_effects(1)
        for treatment_start in (None, 6.0):
            labels = gp_test.effective_labels(IS_TEST4, TIMES4, treatment_start)
            m1 = gp_test.FullFit(TIMES4, labels, values, treatment_start, 6.0, CULTURES4)
            m0 = gp_test.FullFit(TIMES4, labels, values, None, 6.0, CULTURES4, effect=False)
            for fit, parameters in ((m1, [8.0, 0.7, 12.0, 0.4, 0.5, 0.1]), (m0, [8.0, 0.7, 0.5, 0.1])):
                with self.subTest(treatment_start=treatment_start, effect=fit.effect):
                    self.assertAlmostEqual(-fit.negative_log_likelihood(*parameters),
                                           full_matrix_log_likelihood(fit, parameters), places=6)
                    point = np.log(parameters)
                    numeric = approx_fprime(point, lambda log: fit.objective(log)[0], 1e-6)
                    np.testing.assert_allclose(fit.objective(point)[1], numeric, atol=1e-4)

    def test_the_culture_offsets_are_estimated(self):
        fit = gp_test.FullFit(TIMES4, np.zeros(32), with_culture_effects(2), None, 6.0, CULTURES4, effect=False).optimize()
        named = fit.unpack(fit.parameters_)
        self.assertGreater(named["culture_variance"], 10 * named["noise_variance"])

    def test_cultures_move_together_when_relabeled(self):
        masks, exact, total = gp_test.culture_relabelings(IS_TEST4, CULTURES4, np.full(32, "all"), 999)
        self.assertEqual((total, exact, len(masks)), (70, True, 70))
        for mask in masks:
            self.assertEqual(mask.sum(), 16)
            for culture in np.unique(CULTURES4):
                self.assertEqual(len(set(mask[CULTURES4 == culture])), 1)
        self.assertTrue(any(np.array_equal(mask, IS_TEST4) for mask in masks))

    def test_cultures_are_relabeled_only_within_their_block(self):
        # Cultures 1 and 2 of each condition in batch A, 3 and 4 in batch B.
        blocks = np.where(np.isin([culture[-1] for culture in CULTURES4], ["1", "2"]), "batch A", "batch B")
        masks, exact, total = gp_test.culture_relabelings(IS_TEST4, CULTURES4, blocks, 999)
        self.assertEqual((total, exact), (36, True))  # C(4, 2) ways in each of the two batches
        for mask in masks:
            for block in ("batch A", "batch B"):
                self.assertEqual(mask[blocks == block].sum(), IS_TEST4[blocks == block].sum())


class SamplingDesignCalibrationTest(unittest.TestCase):
    """Why the sampling design must be given: with cultures sampled repeatedly and no treatment
    effect, shuffling single samples finds differences that are not there; shuffling cultures does not."""
    SEEDS = range(12)

    @classmethod
    def setUpClass(cls):
        grid = np.linspace(0, 24, 13)
        cls.single, cls.cultures = [], []
        sample_masks, sample_exact, _ = gp_test.relabelings(IS_TEST4, TIMES4, np.full(32, "all"), None, 49)
        culture_masks, culture_exact, _ = gp_test.culture_relabelings(IS_TEST4, CULTURES4, np.full(32, "all"), 999)
        for seed in cls.SEEDS:
            values = with_culture_effects(seed)
            cls.single.append(gp_test.test_cluster(values, TIMES4, IS_TEST4, None, sample_masks, sample_exact, grid)["p_value"])
            cls.cultures.append(gp_test.test_cluster(values, TIMES4, IS_TEST4, None, culture_masks, culture_exact, grid,
                                                     CULTURES4)["p_value"])

    def test_shuffling_single_samples_gives_too_many_small_p_values(self):
        self.assertGreaterEqual(np.mean(np.array(self.single) <= 0.1), 0.5, self.single)

    def test_shuffling_whole_cultures_gives_spread_out_p_values(self):
        self.assertGreater(np.mean(self.cultures), 0.3, self.cultures)
        self.assertLessEqual(np.mean(np.array(self.cultures) <= 0.1), 0.25, self.cultures)


class ScriptTest(unittest.TestCase):
    """The command-line script on a small condition_time_gp results folder."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="micronet-gp-test-"))
        rng = np.random.default_rng(11)
        samples = pd.DataFrame({"sample": [f"{'treated' if test else 'control'}_t{int(time)}_{index % 3 + 1}"
                                           for index, (time, test) in enumerate(zip(TIMES, IS_TEST))],
                                "condition": np.where(IS_TEST, "treated", "control"), "time": TIMES.astype(int),
                                "size_factor": 1.0, "block": "all"}).set_index("sample")
        samples["unit"] = samples.index
        rows, clusters = {}, []
        # Clusters 1 and 3 respond from 0 h on (by 24 h: +3 and -3); cluster 2 does not respond.
        for number, effect in ((1, 3.0), (2, 0.0), (3, -3.0)):
            for gene in range(10):
                name = f"c{number}_{gene:02d}"
                rows[name] = 8 + simulate(effect=effect, noise=0.8, seed=number * 100 + gene) \
                    + rng.normal(0, 0.1, len(TIMES))
                clusters.append({"gene_id": name, "cluster": number, "variance": 1.0, "distance_to_center": 0.1})
        pd.DataFrame.from_dict(rows, orient="index", columns=samples.index).rename_axis("gene_id").to_csv(
            self.directory / "vst_all.tsv", sep="\t")
        samples.to_csv(self.directory / "size_factors.tsv", sep="\t")
        pd.DataFrame(clusters).to_csv(self.directory / "gene_clusters.tsv", sep="\t", index=False)
        self.manifest = {"status": "completed", "experiment_type": "condition_time_gp", "parameters": {"alpha": 0.05},
                         "sampling": {"design": "independent", "units": 18},
                         "contrast": {"variable": "condition", "reference_level": "control", "test_level": "treated"},
                         "time": {"column": "time", "levels": ["0", "6", "24"], "numeric_values": [0, 6, 24]},
                         "clustering": {"status": "completed", "clusters": 3},
                         "outputs": {"vst_all": "vst_all.tsv", "size_factors": "size_factors.tsv",
                                     "gene_clusters": "gene_clusters.tsv"}}
        (self.directory / "manifest.json").write_text(json.dumps(self.manifest))

    def tearDown(self):
        shutil.rmtree(self.directory)

    def run_script(self, *arguments):
        return subprocess.run([sys.executable, str(SCRIPT), str(self.directory), *arguments], capture_output=True, text=True)

    def manifest_now(self):
        return json.loads((self.directory / "manifest.json").read_text())

    def test_writes_the_tables_and_the_test_summary(self):
        result = self.run_script("--treatment-start", "6")
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = self.manifest_now()
        for key, name in gp_test.OUTPUTS.items():
            self.assertEqual(manifest["outputs"][key], name)
        tests = pd.read_csv(self.directory / "cluster_gp_tests.tsv", sep="\t")
        self.assertEqual(list(tests.columns), ["cluster", "n_genes", "log_bf", "permutations", "exact", "p_value",
                                               "q_value", "significant", "diverges_at", "pre_treatment_gap"])
        for value in tests["diverges_at"].dropna():
            self.assertEqual(value, gp_test.gp_trajectories.round_significant(value), "diverges_at has 2 significant figures")
        self.assertEqual(list(tests["permutations"]), [20, 20, 20])
        self.assertTrue(tests["exact"].all())
        # Only 20 ways to relabel the 24 h samples, 3 of 6 treated, so the real labels' mirror is one of
        # them and ties with them: p cannot go below 2/20.
        self.assertTrue((tests["p_value"] >= 0.1 - 1e-12).all())
        self.assertEqual(tests["p_value"][0], 0.1)
        self.assertGreater(tests["p_value"][1], 0.1)
        self.assertTrue((tests["q_value"] >= tests["p_value"] - 1e-12).all())
        self.assertFalse(tests["significant"].any())
        test = manifest["gaussian_process"]["test"]
        self.assertEqual((test["treatment_timing"], test["treatment_start"], test["min_possible_p"]), ("added", 6.0, 0.1))
        self.assertTrue(test["mirror_ties"])
        self.assertEqual(len(test["warnings"]), 1)
        self.assertIn("smallest possible p-value is 0.1,", test["warnings"][0])
        self.assertIn("its mirror", test["warnings"][0])
        self.assertEqual(manifest["gaussian_process"]["conditions"], ["control", "treated"])
        curves = pd.read_csv(self.directory / "cluster_gp_curves.tsv", sep="\t")
        self.assertEqual(sorted(curves["condition"].unique()), ["control", "treated"])
        fits = pd.read_csv(self.directory / "cluster_gp_fits.tsv", sep="\t", keep_default_na=False, na_values=["NA"])
        self.assertEqual(len(fits), 6)
        differences = pd.read_csv(self.directory / "cluster_gp_differences.tsv", sep="\t")
        np.testing.assert_allclose(differences.loc[differences["time"] <= 6, "difference"], 0.0, atol=1e-10)

    def test_from_the_start_is_the_default(self):
        result = self.run_script("--permutations", "99")
        self.assertEqual(result.returncode, 0, result.stderr)
        tests = pd.read_csv(self.directory / "cluster_gp_tests.tsv", sep="\t")
        self.assertNotIn("pre_treatment_gap", tests.columns)
        self.assertEqual(list(tests["permutations"]), [99, 99, 99])
        test = self.manifest_now()["gaussian_process"]["test"]
        self.assertEqual((test["treatment_timing"], test["treatment_start"], test["exact"]), ("from_start", None, False))
        self.assertEqual(list(tests["significant"]), [True, False, True])

    def test_a_treatment_time_at_the_end_is_skipped_with_a_reason(self):
        result = self.run_script("--treatment-start", "24")
        self.assertEqual(result.returncode, 0, result.stderr)
        gp = self.manifest_now()["gaussian_process"]
        self.assertEqual(gp["status"], "skipped")
        self.assertIn("before the last", gp["reason"])
        self.assertFalse((self.directory / "cluster_gp_tests.tsv").exists())

    def test_bad_permutation_counts_and_other_analyses_are_refused(self):
        for value in ("10", "10000"):
            result = self.run_script("--permutations", value)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("from 99 to 9999", result.stderr)
        (self.directory / "manifest.json").write_text(json.dumps({**self.manifest, "experiment_type": "condition_by_time"}))
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("applies only to a Gaussian process comparison", result.stderr)

    def test_repeated_sampling_shuffles_whole_cultures(self):
        samples = pd.read_csv(self.directory / "size_factors.tsv", sep="\t", index_col=0)
        samples["unit"] = samples["condition"] + "_" + samples.index.str.rsplit("_", n=1).str[1]
        samples.to_csv(self.directory / "size_factors.tsv", sep="\t")
        (self.directory / "manifest.json").write_text(json.dumps(
            {**self.manifest, "sampling": {"design": "repeated", "replicate_column": "culture", "units": 6}}))
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        tests = pd.read_csv(self.directory / "cluster_gp_tests.tsv", sep="\t")
        self.assertEqual(list(tests["permutations"]), [20, 20, 20])  # C(6, 3) ways to choose the treated cultures
        test = self.manifest_now()["gaussian_process"]["test"]
        self.assertEqual(test["sampling_design"], "repeated")
        self.assertIn("whole cultures", test["shuffled_within"])
        self.assertIn("relabel the cultures", test["warnings"][0])
        self.assertIn("More cultures per condition", test["warnings"][0])
        fits = pd.read_csv(self.directory / "cluster_gp_fits.tsv", sep="\t")
        self.assertTrue(fits["culture_variance"].notna().all())

    def test_without_a_sampling_design_nothing_is_tested(self):
        manifest = {key: value for key, value in self.manifest.items() if key != "sampling"}
        (self.directory / "manifest.json").write_text(json.dumps(manifest))
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        gp = self.manifest_now()["gaussian_process"]
        self.assertEqual(gp["status"], "skipped")
        self.assertIn("sampling design", gp["reason"])
        self.assertFalse((self.directory / "cluster_gp_tests.tsv").exists())


if __name__ == "__main__":
    unittest.main()
