"""Package a completed RNA-seq results directory for delivery.

Usage:
    python package_results.py RESULTS_DIR ZIP_PATH --job-number N [--time-unit UNIT]

UNIT (for example hours) is named beside times in the README.

Writes significant_genes.tsv (not for condition_time_gp, which tests gene
clusters rather than genes) and README.txt into RESULTS_DIR, then zips every
file in RESULTS_DIR into ZIP_PATH under the folder rnaseq_results_job<N>/.
"""
import argparse
import csv
import json
import math
import textwrap
import zipfile
from datetime import datetime, timezone
from pathlib import Path

GP_TYPE = "condition_time_gp"
SIGNIFICANT_GENES = "significant_genes.tsv"
README = "README.txt"
DESCRIPTIONS = {
    README: "This file.",
    "manifest.json": "Machine-readable summary: settings, gene counts at each step, software versions, warnings.",
    "deseq2_results.tsv": "Every tested gene: baseMean, log2FoldChange, lfcSE, stat, pvalue, padj, significant, and why padj is missing (padj_na_reason).",
    SIGNIFICANT_GENES: "The significant rows of deseq2_results.tsv.",
    "size_factors.tsv": "DESeq2 median-of-ratios size factor for each sample.",
    "normalized_counts.tsv": "Raw counts divided by each sample's size factor.",
    "vst_all.tsv": "Variance-stabilized expression (log2-like scale) for every gene that passed the low-count filter.",
    "vst_significant.tsv": "The significant genes' rows of vst_all.tsv. Use these values for heatmaps and clustering.",
    "pca.pdf": "Principal component plot of samples, from the 500 most variable genes of vst_all.tsv.",
    "pca_coordinates.tsv": "The sample coordinates plotted in pca.pdf.",
    "ma_plot.pdf": "Fold change against mean expression; significant genes colored.",
    "volcano_plot.pdf": "Fold change against -log10 p-value; significant genes colored.",
    "group_means_vst.tsv": "Mean VST value of every gene in each group (condition and time point), one row per gene and group, "
                           "with the numeric time (time_value) when the times are numbers. Use these for trajectory plots and modeling.",
    "top_gene_trajectories.pdf": "The 24 most significant genes over time, as z-scores on an evenly spaced time axis: group means as lines, each sample as a dot, adjusted p-value in the corner.",
    "gene_clusters.tsv": "The cluster of each clustered gene, with its padj, largest fold change, and distance from its cluster's "
                         "average pattern (small = typical member). Sorted by cluster, most typical genes first.",
    "cluster_profiles.tsv": "Each cluster's average pattern: mean and standard deviation of the genes' z-scores in every group "
                            "(condition and time point), with the numeric time (time_value).",
    "cluster_selection.tsv": "The silhouette score and within-cluster spread for each number of clusters tried; chosen marks the one used.",
    "cluster_trajectories.pdf": "One panel per cluster: each gene's z-scored pattern over time as a thin line, the cluster average in bold.",
    "cluster_selection.pdf": "Silhouette score against the number of clusters, with the number used circled.",
    "cluster_gp_points.tsv": "The values the curves were fitted to: each sample's mean z-score over its cluster's genes.",
    "cluster_gp_curves.tsv": "Each cluster's Gaussian process curve: mean, standard deviation and 95% band at 100 times "
                             "across the measured range, per condition.",
    "cluster_gp_fits.tsv": "The fitted curve settings per cluster and condition: lengthscale (how quickly the curve can bend, "
                           "in time units), signal and noise variance, and log-likelihood. lengthscale_at_limit is lower or "
                           "upper when the lengthscale sits on its allowed limit, so the limit rather than the data set "
                           "how smooth the curve is.",
    "cluster_gp_differences.tsv": "The difference between the two conditions' curves per cluster, with its 95% band.",
    "cluster_gp_curves.pdf": "One page per cluster, drawn like MicroNet's growth Gaussian Process Plot: the curve and 95% band "
                             "per condition, with each sample as a faint dot.",
    "enrichment_results.tsv": "Fisher's exact test for every gene set and annotation term tested: genes in the set with the term "
                              "(set_genes_with_term) out of the set's annotated genes (set_genes), the term's genes among all tested "
                              "annotated genes (term_genes of universe_genes), expected count, fold enrichment, p-value, adjusted "
                              "p-value, and the genes.",
    "enrichment_significant.tsv": "The significant rows of enrichment_results.tsv.",
    "enrichment.pdf": "One page per gene set and annotation source: the 15 terms with the lowest adjusted p-values; "
                      "significant terms in red, with genes in the set / annotated genes in the set at each bar.",
    "cluster_gp_differences.pdf": "One page per cluster: how the test condition's curve differs from the reference's over time, "
                                  "with its 95% band; shaded red where the test condition is higher (band above 0) "
                                  "and blue where it is lower (band below 0).",
    "cluster_gp_tests.tsv": "The test of each cluster: genes used (n_genes), log Bayes factor of M1 (a difference) against M0 "
                            "(none) (log_bf), relabelings used (permutations; exact is TRUE when every possible relabeling "
                            "was used), p-value, Benjamini-Hochberg q-value, significant, and the first time the "
                            "difference band excludes 0 (diverges_at, 2 significant figures: an estimate from the curve, "
                            "not a measured time; pre_treatment_gap when a treatment time was given).",
}
# condition_time_gp files whose content differs from the DESeq2 runs'.
GP_DESCRIPTIONS = {
    "deseq2_results.tsv": "Every gene that passed the low-count filter, with its mean normalized count (baseMean). "
                          "This analysis runs no gene-by-gene test.",
    "cluster_gp_fits.tsv": "The fitted settings of both models per cluster (model: M0, one shared curve; M1, an average curve "
                           "plus or minus half the difference): lengthscale, signal variance, the difference's "
                           "lengthscale and variance (M1), culture variance (repeated sampling), noise variance, and log-likelihood. "
                           "lengthscale_at_limit and effect_lengthscale_at_limit are lower or upper when a lengthscale "
                           "sits on its allowed limit, so the limit rather than the data set how smooth the curve is.",
    "gene_clusters.tsv": "The cluster of each clustered gene, with its variance across all samples (genes were kept by it) "
                         "and distance from its cluster's average pattern (small = typical member). Sorted by cluster, "
                         "most typical genes first.",
}
TIME_COURSE_RESULTS = ("Every tested gene: baseMean, the likelihood ratio test statistic (stat), pvalue, padj, significant, "
                       "why padj is missing (padj_na_reason), and log2 fold changes at each time point (log2FC_* columns; "
                       "max_abs_log2FC is the largest of them in absolute value).")
NA_REASONS = {
    "cooks_outlier": "a sample had an extreme count (Cook's distance), so no p-value was computed",
    "independent_filtering": "the gene's mean count was too low to be tested usefully (independent filtering)",
}


def write_significant_genes(directory, results_name):
    """Copy the significant rows verbatim, so numbers match deseq2_results.tsv exactly."""
    with open(directory / results_name, newline="") as source, \
            open(directory / SIGNIFICANT_GENES, "w", newline="") as target:
        reader = csv.reader(source, delimiter="\t")
        writer = csv.writer(target, delimiter="\t", lineterminator="\n")
        header = next(reader)
        column = header.index("significant")
        writer.writerow(header)
        for row in reader:
            if row[column].upper() == "TRUE":
                writer.writerow(row)


def with_unit(value, time):
    """A time value with the user's unit when one was given: "6 hours", else "6"."""
    unit = (time or {}).get("unit")
    return f"{value} {unit}" if unit else f"{value}"


def time_points_label(time):
    """The heading of the time point list: "Time points (time, in hours)"."""
    unit = time.get("unit")
    return f"Time points ({time['column']}, in {unit})" if unit else f"Time points ({time['column']})"


def comparison_lines(manifest):
    """How to read the test and the fold changes, for each experiment type."""
    contrast, time = manifest.get("contrast"), manifest.get("time")
    if not time:
        test, reference = contrast["test_level"], contrast["reference_level"]
        return [f"  Comparison: {contrast['log2_fold_change']}.",
                f"    A positive log2 fold change means higher expression in {test} than in {reference}."]

    levels = ", ".join(str(level) for level in time["levels"])
    lines = [f"  Question: {manifest.get('question', '')}",
             f"  {time_points_label(time)}, treated as categories: {levels}"]
    if manifest["experiment_type"] == "condition_by_time":
        test, reference = contrast["test_level"], contrast["reference_level"]
        lines += [
            "  Test: likelihood ratio test of the condition-by-time interaction. A significant gene's",
            f"    difference between {test} and {reference} changes over time; genes that differ by the same",
            "    amount at every time point are not called.",
            f"  log2FC_{test}_vs_{reference}_at_time_T: log2({test} / {reference}) at time T.",
        ]
    else:
        lines += [
            "  Test: likelihood ratio test of time. A significant gene changes at one or more time points.",
            f"  log2FC_time_T_vs_{time['baseline']}: log2(expression at time T / expression at time {time['baseline']}).",
        ]
    return lines


def baseline_meaning(difference):
    """How the actual silhouette compares with the shuffled baseline. A raw silhouette has no
    fixed meaning here: with genes z-scored over only a few groups, random patterns score high
    too (test/scripts/rnaseq_clustering_test.py), so only the difference is interpreted."""
    if difference < 0.05:
        return "no better separated than random patterns; treat the clusters as an arbitrary split"
    if difference < 0.15:
        return ("only slightly better separated than random patterns; a convenient split of a "
                "continuum, not distinct groups")
    return "clearly better separated than random patterns"


def clustering_intro(clustering, selection):
    """How the genes were chosen and grouped: significant genes by group means (DESeq2 runs),
    or the most variable genes by their values in every sample (condition_time_gp)."""
    if not selection:
        return [
            "  The significant genes were grouped by the shape of their change over time.",
            "  1. Each gene's mean expression (vst) in every group (condition and time point) was",
            "     converted to z-scores (its own mean subtracted, divided by its own standard deviation),",
            "     so genes with the same pattern group together however highly they are expressed.",
        ]
    chosen = (f"the {selection['requested_percent']:g}% you chose" if selection.get("chosen_by") == "user"
              else "chosen automatically")
    return [
        "  The genes were chosen and grouped without using the condition labels, so the labels can be",
        "  shuffled to test the clusters (CLUSTER TEST below).",
        *textwrap.wrap(f"1. The {selection['kept']} most variable genes ({selection['percent']:g}% of the "
                       f"{selection['genes_after_prefilter']} that passed the low-count filter; {chosen}) were kept, "
                       "ranked by the variance of their vst values across all samples.",
                       width=94, initial_indent="  ", subsequent_indent="     "),
        "     Each gene's vst value in every sample was converted to z-scores (its own mean subtracted,",
        "     divided by its own standard deviation), so genes that rise and fall in the same samples",
        "     group together however highly they are expressed.",
    ]


def clustering_lines(clustering, selection=None):
    """The CLUSTERS section of the README, or nothing when clustering did not run."""
    if not clustering:
        return []
    lines = ["", "CLUSTERS"]
    if clustering.get("status") != "completed":
        return lines + [f"  Not clustered: {clustering.get('reason', 'clustering did not run')}"]
    if clustering["chosen_by"] == "user":
        how = f"You chose {clustering['clusters']} clusters."
    else:
        how = (f"{clustering['clusters']} clusters: of the numbers tried (2 to 10), this one gave the highest\n"
               "  silhouette score (see cluster_selection.pdf).")
    sizes = ", ".join(f"{number}: {size}" for number, size in enumerate(clustering["cluster_sizes"], start=1))
    lines += [
        *clustering_intro(clustering, selection),
        "  2. k-means clustering (k-means++ starts, 10 restarts, fixed seed, so reruns give the",
        "     same clusters) grouped the patterns. Clusters are numbered by size, largest first.",
        f"  {how}",
        f"  Genes clustered: {clustering['genes_clustered']}"
        + (f" ({clustering['genes_excluded']} {'selected' if selection else 'significant'} genes without a usable "
           "pattern were left out)" if clustering.get("genes_excluded") else ""),
        f"  Cluster sizes: {sizes}",
        f"  Silhouette score: {clustering['silhouette']:.2f} (from -1 to 1; higher means genes sit closer to their own",
        "    cluster than to the next one).",
    ]
    if clustering.get("silhouette_sampled_genes"):
        lines.append(f"    The score was computed on a fixed random sample of {clustering['silhouette_sampled_genes']} genes.")
    baseline = clustering.get("silhouette_baseline")
    if baseline:
        lines += [
            f"  Silhouette reliability check (k = {baseline['k']}):",
            f"    Actual silhouette: {baseline['actual']:.2f}",
            f"    Shuffled baseline (average of {baseline['shuffles']}): {baseline['shuffled_mean']:.2f}",
            f"    Difference: {baseline['difference']:+.2f}",
            *textwrap.wrap(f"Reading: {baseline_meaning(baseline['difference'])}.", width=92,
                           initial_indent="    ", subsequent_indent="      "),
            "    For the baseline, each gene's values were shuffled across its groups and the shuffled data",
            "    was clustered with the same k. This keeps each gene's shape (for example, a single spike)",
            "    but scrambles its timing, so genes no longer share when they change. Similar shapes still",
            "    group together by chance, so shuffled data also gets a silhouette score; the difference",
            "    shows how much the real timing adds.",
        ]
    else:
        groups = len(clustering.get("groups") or [])
        few = f"only {groups} groups" if groups else "only a few groups"
        lines += [
            "  A silhouette score alone cannot show the clusters are real: with " + few + " per gene,",
            "  randomly timed patterns also score well. To compare with shuffled data, run again with the",
            "  random-baseline check turned on.",
        ]
    return lines


def format_time(value):
    """Times from the curve grid, to one decimal place (0.484848 -> 0.5, 24.0 -> 24)."""
    return f"{round(float(value), 1):g}"


def format_estimate(value, digits=2):
    """A time estimated from the curve grid, to 2 significant figures (1.939394 -> 1.9,
    20.12 -> 20, 168.4 -> 170), never in exponent form. Matches round_significant in
    gp_trajectories.py, which rounds diverges_at in cluster_gp_tests.tsv."""
    value = float(value)
    if value == 0 or not math.isfinite(value):
        return f"{value:g}"
    rounded = round(value, digits - 1 - math.floor(math.log10(abs(value))))
    return f"{rounded:g}"


def limit_lines(limits, curves):
    """How many curves had their smoothness set by a lengthscale limit (see cluster_gp_fits.tsv)."""
    if not limits or not curves:
        return []
    lower, upper = limits.get("lower", 0), limits.get("upper", 0)
    if not lower and not upper:
        return ["  Every curve's smoothness was fitted from the data (no lengthscale at a limit)."]
    parts = []
    if lower:
        parts.append(f"{lower} of {curves} curves are as bendy as allowed (the data would bend faster), so their shape"
                     " between time points comes from that limit rather than the data")
    if upper:
        parts.append(f"{upper} of {curves} are as flat as allowed")
    text = "  " + "; ".join(parts) + ". These are marked in the lengthscale_at_limit column of cluster_gp_fits.tsv."
    return textwrap.wrap(text, width=94, subsequent_indent="  ")


def gaussian_process_lines(gp, time):
    """The GAUSSIAN PROCESS CURVES section of the README, or nothing when the stage did not run."""
    if not gp:
        return []
    lines = ["", "GAUSSIAN PROCESS CURVES"]
    if gp.get("status") != "completed":
        return lines + [f"  No curves: {gp.get('reason', 'the curves could not be fitted')}"]
    lines += [
        "  Each cluster's pattern was drawn as a smooth curve over time (cluster_gp_curves.pdf).",
        "  1. For every sample, the z-scores of the cluster's genes were averaged, giving one value",
        "     per sample. Each sample counts once, because genes measured in the same sample share",
        "     that sample's errors.",
        "  2. A Gaussian process (RBF kernel plus noise, the model AMiGA uses for growth curves) was",
        "     fitted to those values at the actual times, by maximum likelihood. The curve may not",
        f"     bend faster than over {format_time(gp['min_lengthscale'])} "
        f"{time.get('unit') or time.get('column', 'time') + ' units'} (half the largest gap between",
        "     time points), so it does not sag back to zero inside a long gap.",
        *limit_lines(gp.get("lengthscale_at_limits"), gp.get("curves")),
        "  The band is the 95% interval of the cluster's mean curve: narrow where replicates agree,",
        "  wide between time points. Between time points the curve is an interpolation, not a",
        "  measurement: a smooth curve can rise above the highest measured value (or dip below the",
        "  lowest) between time points, so where a peak falls between measurements is a guess. Trust",
        "  the curve at the measured times, and use the band's width between them as the uncertainty.",
    ]
    difference = gp.get("difference")
    if difference:
        test, reference = difference["test_level"], difference["reference_level"]
        if gp.get("test"):
            lines += [
                f"  cluster_gp_differences.pdf shows {test} minus {reference} for each cluster (the",
                "  difference g(t) of model M1, CLUSTER TEST below). Where the band excludes 0, the curves differ",
                "  beyond replicate variation. Whether a cluster differs at all is decided by the cluster test;",
                "  these times say when:",
            ]
        else:
            lines += [
                f"  cluster_gp_differences.pdf shows {test} minus {reference} for each cluster. Where the band",
                "  excludes 0, the curves differ beyond replicate variation. This describes the clusters; it",
                "  is not a new significance test (the genes were already selected and grouped using the same",
                "  data), so treat small differences with caution:",
            ]
        for number, intervals in difference["intervals"].items():
            if intervals:
                ranges = "; ".join(f"{interval['direction']} in {test} from {format_estimate(interval['start'])} to "
                                   f"{format_estimate(interval['end'])}" for interval in intervals)
            else:
                ranges = "no clear difference"
            lines.append(f"    Cluster {number}: {ranges}")
    return lines


def enrichment_lines(enrichment, directory):
    """The FUNCTIONAL ENRICHMENT section of the README, or nothing when no annotation table was given."""
    if not enrichment:
        return []
    lines = ["", "FUNCTIONAL ENRICHMENT"]
    if enrichment.get("status") != "completed":
        return lines + [f"  Not tested: {enrichment.get('reason', 'enrichment could not be computed')}"]
    low, high = enrichment["term_size_limits"]
    lines += [
        f"  Annotation table: {enrichment.get('annotation_file', '')}",
        "  For each gene set and annotation term, a one-sided Fisher's exact test asked whether",
        "  the set has more genes with the term than expected by chance. The comparison genes",
        "  (universe) are the genes DESeq2 tested that have at least one annotation in that source.",
        f"  Terms with {low} to {high} such genes were tested. P-values were adjusted (Benjamini-Hochberg)",
        f"  within each gene set and source; terms with adjusted p < {enrichment['alpha']:g} are significant.",
        "  Results depend on the annotations' quality, and gene sets were chosen from the same data,",
        "  so read the terms as leads to follow up.",
        "  Annotated genes among the tested genes: " + "; ".join(
            f"{source} {info['annotated_tested_genes']} of {info['tested_genes']} ({info['coverage']:.0%})"
            for source, info in enrichment["sources"].items()),
    ]
    significant = directory / "enrichment_significant.tsv"
    table = []
    if significant.is_file():
        with open(significant, newline="") as handle:
            table = list(csv.DictReader(handle, delimiter="\t"))
    for gene_set in [entry["name"] for entry in enrichment["gene_sets"]]:
        rows = [row for row in table if row["gene_set"] == gene_set]
        lines.append(f"  {gene_set} ({len(rows)} significant term{'' if len(rows) == 1 else 's'})" + (":" if rows else ""))
        for row in rows[:5]:
            name = f"{row['description']} ({row['term']})" if row["description"] else row["term"]
            lines.append(f"    {row['source']} {name}: {row['set_genes_with_term']} of {row['set_genes']} genes, "
                         f"padj {float(row['padj']):.2g}")
        if len(rows) > 5:
            lines.append(f"    ... {len(rows) - 5} more in enrichment_significant.tsv")
    for skipped in enrichment.get("skipped", []):
        lines.append(f"  Not tested: {skipped['gene_set']} against {skipped['source']}: {skipped['reason']}.")
    return lines


def gp_analysis_lines(manifest):
    """The ANALYSIS, GENES and HOW THE RESULTS WERE COMPUTED sections for condition_time_gp."""
    parameters, genes, samples = manifest["parameters"], manifest["genes"], manifest["samples"]
    contrast, time = manifest["contrast"], manifest["time"]
    test = (manifest.get("gaussian_process") or {}).get("test") or {}
    sampling = manifest.get("sampling") or {}
    if sampling.get("design") == "repeated":
        collected = f"each culture (column {sampling['replicate_column']}) was sampled at several time points"
    else:
        collected = "each sample is its own culture, harvested once"
    start = test.get("treatment_start")
    treatment = ("present from the start (the conditions may differ at every time point)" if start is None
                 else f"added at {time['column']} {with_unit(format_time(start), time)} (samples up to then are an untreated baseline)")
    groups = ", ".join(f"{level}: {count}" for level, count in samples["per_group"].items())
    excluded = samples["in_input"] - samples["in_model"]
    clustered = (manifest.get("clustering") or {}).get("genes_clustered")
    return [
        "ANALYSIS",
        "  Method: Gaussian process comparison of gene clusters (B-GREAT); DESeq2 only normalized the counts",
        f"  Design formula: {manifest['design']}",
        f"  Question: {manifest.get('question', '')}",
        f"  Conditions: {contrast['test_level']} compared with {contrast['reference_level']} (the reference)",
        f"  {time_points_label(time)}: {', '.join(str(level) for level in time['levels'])}",
        f"  Sampling: {collected}",
        f"  Treatment: {treatment}",
        f"  Samples in the model: {samples['in_model']} ({groups})"
        + (f"; {excluded} other samples were excluded" if excluded else ""),
        f"  Significant clusters: q-value < {parameters['alpha']} (see CLUSTER TEST)",
        "",
        "GENES",
        f"  In the count matrix: {genes['in_input']}",
        f"  Passed the low-count filter (>= {parameters['prefilter']['min_count']} counts in at least "
        f"{genes['prefilter_min_samples']} samples): {genes['passed_prefilter']}",
        *([f"  Clustered: {clustered} (the most variable; see CLUSTERS)"] if clustered is not None else []),
        "  No gene-by-gene test is run in this analysis; the gene clusters are tested instead.",
        "",
        "HOW THE RESULTS WERE COMPUTED",
        "  1. Genes with too few counts were removed.",
        "  2. DESeq2 estimated size factors and dispersions from all remaining genes. No gene was tested.",
        f"  3. The variance-stabilizing transformation ({manifest['vst_method']}, blind = "
        f"{str(parameters['vst_blind']).upper()}) was applied to all remaining genes.",
        "  4. The most variable genes were grouped into clusters without using the condition labels",
        "     (CLUSTERS).",
        "  5. Each cluster was tested for a different course over time between the conditions",
        "     (CLUSTER TEST).",
        "",
    ]


def read_tsv(path):
    with open(path, newline="") as source:
        return list(csv.DictReader(source, delimiter="\t"))


def cluster_test_lines(manifest, directory):
    """The CLUSTER TEST section of a condition_time_gp README."""
    gp = manifest.get("gaussian_process") or {}
    test = gp.get("test")
    lines = ["", "CLUSTER TEST (B-GREAT)"]
    if gp.get("status") != "completed" or not test:
        return lines + [f"  Not tested: {gp.get('reason', 'the cluster test did not run')}"]
    contrast, time = manifest["contrast"], manifest["time"]
    column = time["column"]
    reference, treated = contrast["reference_level"], contrast["test_level"]
    start = test.get("treatment_start")
    used = (f"all {test['relabelings']} possible relabelings" if test["exact"]
            else f"{test['relabelings']} random relabelings of the {test['distinct_relabelings']} possible")
    lines += [
        f"  Does each cluster follow a different course over time in {treated} than in {reference}?",
        "  1. Each sample's value for a cluster is the mean z-score of the cluster's genes (as in the",
        "     curves above). Two Gaussian process models were fitted to those values:",
        "       M0, no difference: one curve f(t) for every sample;",
        f"       M1, a difference: {reference} = f(t) - g(t)/2 and {treated} = f(t) + g(t)/2, where f(t) is",
        f"       the average course and g(t) the difference ({treated} - {reference})"
        + ("." if start is None else ","),
        *([f"       0 at the treatment time ({column} {with_unit(format_time(start), time)})."] if start is not None else []),
        *(["     Samples up to the treatment time count as untreated in both conditions."] if start is not None else []),
        *(["     Each culture also gets its own offset in both models, since its samples move together."]
          if test.get("sampling_design") == "repeated" else []),
        "     Both conditions get the same freedom, so swapping which one is the reference gives the",
        "     same log_bf and p-value.",
        "  2. log_bf is the log-likelihood of M1 minus that of M0. M1 has more freedom, so log_bf is",
        "     almost always above 0 and is not read on its own.",
        *textwrap.wrap(f"3. The p-value compares it with relabeled data: the condition labels were shuffled among "
                       f"{test['shuffled_within']}, using {used}. p is the share of relabelings scoring at least "
                       "as high as the real labels. This is valid because the genes and clusters were chosen "
                       "without the labels.", width=94, initial_indent="  ", subsequent_indent="     "),
        f"  4. q-values adjust the clusters' p-values together (Benjamini-Hochberg); significant: q < {test['alpha']:g}.",
        f"  The smallest p-value these relabelings can give is {test['min_possible_p']:.3g}"
        + (" (each relabeling and its mirror, with every label swapped, score the same)." if test.get("mirror_ties")
           else "."),
        f"  Significant clusters: {test['significant_clusters']} of {(manifest.get('clustering') or {}).get('clusters', '?')}",
    ]
    tests_name = manifest.get("outputs", {}).get("gp_tests")
    if tests_name and (directory / tests_name).is_file():
        for row in read_tsv(directory / tests_name):
            verdict = "differs" if row["significant"].upper() == "TRUE" else "no significant difference"
            when = (f"; the band first excludes 0 at {column} {with_unit(format_estimate(row['diverges_at']), time)}"
                    if row.get("diverges_at") not in (None, "", "NA") else "")
            lines.append(f"    Cluster {row['cluster']} ({row['n_genes']} genes): log_bf {float(row['log_bf']):.2f}, "
                         f"p = {float(row['p_value']):.3g}, q = {float(row['q_value']):.3g}, {verdict}{when}")
    for warning in test.get("warnings") or []:
        lines += textwrap.wrap(f"Note: {warning}", width=94, initial_indent="  ", subsequent_indent="    ")
    return lines


def deseq2_analysis_lines(manifest):
    """The ANALYSIS, GENES and HOW THE RESULTS WERE COMPUTED sections for a DESeq2 test."""
    parameters, genes, samples = manifest["parameters"], manifest["genes"], manifest["samples"]
    time_course = bool(manifest.get("time"))
    significance = f"adjusted p-value (padj) < {parameters['alpha']}"
    if parameters["lfc_threshold"] > 0:
        how = ("tested by DESeq2 (lfcThreshold)" if parameters["lfc_test"] == "deseq2"
               else "applied after testing")
        size = "largest |log2 fold change| across time points" if time_course else "|log2 fold change|"
        significance += f" and {size} >= {parameters['lfc_threshold']}, {how}"
    groups = ", ".join(f"{level}: {count}" for level, count in samples["per_group"].items())
    excluded = samples["in_input"] - samples["in_model"]

    lines = [
        "ANALYSIS",
        f"  Method: DESeq2 differential expression ({manifest['experiment_type'].replace('_', '-')})",
        f"  Design formula: {manifest['design']}",
        *comparison_lines(manifest),
        f"  Samples in the model: {samples['in_model']} ({groups})"
        + (f"; {excluded} other samples were excluded" if excluded else ""),
        f"  Significant genes: {significance}",
        "",
        "GENES",
        f"  In the count matrix: {genes['in_input']}",
        f"  Passed the low-count filter (>= {parameters['prefilter']['min_count']} counts in at least "
        f"{genes['prefilter_min_samples']} samples): {genes['passed_prefilter']}",
        f"  Tested: {genes['tested']}",
    ]
    for reason, count in genes["padj_na"].items():
        if count:
            lines.append(f"  No adjusted p-value for {count} genes: {NA_REASONS.get(reason, reason)}")
    if genes.get("significant_up") is not None:
        lines.append(f"  Significant: {genes['significant']} ({genes['significant_up']} higher and "
                     f"{genes['significant_down']} lower in {manifest['contrast']['test_level']})")
    else:
        lines.append(f"  Significant: {genes['significant']}")
    lines += [
        "",
        "HOW THE RESULTS WERE COMPUTED",
        "  1. Genes with too few counts were removed.",
        "  2. DESeq2 estimated size factors and dispersions from all remaining genes and",
        "     tested each gene on the raw counts.",
        f"  3. The variance-stabilizing transformation ({manifest['vst_method']}, blind = "
        f"{str(parameters['vst_blind']).upper()}) was applied to all remaining genes.",
        "  4. Only then were significant genes selected, so vst_significant.tsv holds values",
        "     transformed together with the whole dataset.",
        "",
    ]
    return lines


def readme(manifest, job_number, files, directory=None):
    gp_test = manifest["experiment_type"] == GP_TYPE
    directory = Path(directory) if directory else Path(".")
    lines = [
        f"MicroNet RNA-seq results, Job #{job_number}",
        f"Created {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC",
        "",
    ]
    lines += gp_analysis_lines(manifest) if gp_test else deseq2_analysis_lines(manifest)
    lines += clustering_lines(manifest.get("clustering"), manifest.get("gene_selection"))
    lines += gaussian_process_lines(manifest.get("gaussian_process"), manifest.get("time") or {})
    if gp_test:
        lines += cluster_test_lines(manifest, directory)
    lines += enrichment_lines(manifest.get("enrichment"), directory)
    lines += [
        "",
        "FILES",
    ]
    if gp_test:
        descriptions = {**DESCRIPTIONS, **GP_DESCRIPTIONS}
    elif manifest.get("time"):
        descriptions = {**DESCRIPTIONS, "deseq2_results.tsv": TIME_COURSE_RESULTS}
    else:
        descriptions = {**DESCRIPTIONS}
    lines += [f"  {name}\n      {descriptions.get(name, '')}".rstrip() for name in files]
    if manifest.get("warnings"):
        lines += ["", "WARNINGS FROM THE ANALYSIS"] + [f"  - {warning}" for warning in manifest["warnings"]]
    versions = manifest["versions"]
    lines += [
        "",
        "SOFTWARE",
        f"  {versions['R']}; DESeq2 {versions['DESeq2']}",
        "",
        "CITATION",
        "  Love MI, Huber W, Anders S (2014). Moderated estimation of fold change and",
        "  dispersion for RNA-seq data with DESeq2. Genome Biology 15:550.",
    ]
    if (manifest.get("gaussian_process") or {}).get("status") == "completed":
        lines += ["  Rasmussen CE, Williams CKI (2006). Gaussian Processes for Machine Learning. MIT Press.",
                  "  Midani FS, Collins J, Britton RA (2021). AMiGA: software for automated analysis of",
                  "  microbial growth assays. mSystems 6:e00508-21."]
    if (manifest.get("gaussian_process") or {}).get("test"):
        lines += ["  Tonner PD, Darnell CL, Engelhardt BE, Schmid AK (2017). Detecting differential growth of",
                  "  microbial populations with Gaussian process regression. Genome Research 27:320-333."]
    if (manifest.get("enrichment") or {}).get("status") == "completed":
        lines += ["  Fisher RA (1922). On the interpretation of chi-squared from contingency tables, and the",
                  "  calculation of P. Journal of the Royal Statistical Society 85:87-94.",
                  "  Benjamini Y, Hochberg Y (1995). Controlling the false discovery rate. Journal of the",
                  "  Royal Statistical Society B 57:289-300."]
    lines += [
        "",
    ]
    return "\n".join(lines)


def main(results_dir, zip_path, job_number, time_unit=None):
    directory = Path(results_dir)
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest.get("time"):
        # For the README's wording only; the manifest on disk is not changed.
        manifest["time"]["unit"] = time_unit
    if manifest.get("status") != "completed":
        raise SystemExit("The differential expression results are incomplete; nothing was packaged.")

    if manifest.get("experiment_type") == GP_TYPE:
        (directory / SIGNIFICANT_GENES).unlink(missing_ok=True)
    else:
        write_significant_genes(directory, manifest["outputs"]["results"])
    files = sorted({path.name for path in directory.iterdir() if path.is_file()} | {README},
                   key=lambda name: (list(DESCRIPTIONS).index(name) if name in DESCRIPTIONS else len(DESCRIPTIONS), name))
    (directory / README).write_text(readme(manifest, job_number, files, directory))

    folder = f"rnaseq_results_job{job_number}"
    zip_path = Path(zip_path)
    partial = zip_path.with_name(zip_path.name + ".partial")
    with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(directory / name, f"{folder}/{name}")
    partial.replace(zip_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("results_dir")
    parser.add_argument("zip_path")
    parser.add_argument("--job-number", required=True)
    parser.add_argument("--time-unit", help="the time column's unit, for the README (for example hours)")
    arguments = parser.parse_args()
    main(arguments.results_dir, arguments.zip_path, arguments.job_number, arguments.time_unit)
