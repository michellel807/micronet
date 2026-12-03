# MicroNet

**A web application for modeling and analyzing microbial population growth data.**

MicroNet is a web-based tool that models microbial population dynamics using Gaussian Processes regression. It helps researchers analyze how microbes adapt to various environmental stressors, providing insights into microbial resilience.
The platform is a user-friendly implementation of the AMiGA Python package developed by Firas: https://firasmidani.github.io/amiga/.

---


## 🛠️ Quick Start

#### `For Windows, change the bin/rails setting from CRLF into LF`
#### `For macOS, some modifications to the Dockerfile may be needed`

The container uses Ruby 4.0.9, Rails 8.1.4, and Python 3.12. Browser assets
use Sprockets/import maps; Node, Yarn, and Webpacker are not required.
Dependency compatibility limits, security fixes, and deployment follow-ups are
recorded in [SECURITY_REVIEW.md](SECURITY_REVIEW.md).

### 1. Build the web with docker.

```bash
docker-compose build web
```

### 2. Copy the .env.example into place.

```bash
cp .env.example .env
```

### 3. Create the database.

```bash
docker-compose run --rm web bash -c "bin/rails db:create"
```

### 4. Migrate the database.

```bash
docker-compose run --rm web bash -c "bin/rails db:migrate RAILS_ENV=development"
```

### 5. Access the Application

- **Web App**: http://localhost:3000
- **Email Interface**: http://localhost:9000

---

## 🔧 Development

### Starting Development Server

```bash
# Remove stale server PID if switching branches
rm -f tmp/pids/server.pid

# Start development server
docker-compose up

# End all services
docker-compose down
```

Local development runs at http://localhost:3000. The Nginx HTTPS proxy is
optional and starts only with `docker compose --profile server up`. It requires
the server's `micronet-01.oit.duke.edu` certificates under `/etc/letsencrypt`.

### Running Tests

```bash
docker-compose run --rm test
docker compose run --rm web python -m unittest discover -s test/scripts -p '*_test.py'
docker compose run --rm web bin/security
```

The Python suite includes the RNA-seq DESeq2 tests
(`test/scripts/deseq2_analysis_test.py`), which need the image's R and DESeq2
and are skipped where `Rscript` is unavailable. They compare
`lib/scripts/rnaseq/deseq2_analysis.R` with an independent reference, check
recovery of simulated truth, and check input validation. Regenerate the example
RNA-seq inputs with
`docker compose run --rm web python test/scripts/rnaseq_simulation.py lib/examplefiles/rnaseq`
(add `--time-course` for the time-course example).

RNA-seq jobs run as `RnaSeqAnalyzer` Delayed::Jobs (`app/models/rna_seq/pipeline.rb`):
DESeq2, then plots, then a zip with a README that is emailed to the user.
Three experiment types are supported (`lib/scripts/rnaseq/R/designs.R`):
`two_condition` (Wald test, PCA/MA/volcano plots), and two likelihood ratio
tests with time points as categories: `time_course` (does a gene change over
time, optionally within one condition) and `condition_by_time` (does it change
differently over time between two conditions). Time courses also write
`group_means_vst.tsv`, the mean VST per condition and time point with numeric
times, for trajectory modeling, and plot the top genes over time.
Time courses then cluster their significant genes by pattern
(`lib/scripts/rnaseq/cluster_genes.py`): each gene's group means are z-scored
and grouped with k-means, and the number of clusters is the k from 2 to 10 with
the highest silhouette score unless the user sets one under Advanced settings.
This writes `gene_clusters.tsv`, `cluster_profiles.tsv` (each cluster's mean
pattern, the input for Gaussian process trajectories) and
`cluster_selection.tsv`, plotted as `cluster_trajectories.pdf` and
`cluster_selection.pdf`. Each cluster then gets a smooth Gaussian process curve
(`lib/scripts/rnaseq/gp_trajectories.py`): each sample's mean z-score over the
cluster's genes is fitted with an RBF-plus-noise GP at the numeric times
(`cluster_gp_curves.tsv` and `.pdf`; condition-by-time runs also get
`cluster_gp_differences.tsv` and `.pdf`). The PDFs have one page per cluster,
drawn with the growth GP plot's helpers in `lib/scripts/otherscripts/gpplot.py`
so both look the same. Non-numeric time points skip the
curves with a note. Clustering and curves are optional stages: if either fails,
the job still delivers the DESeq2 results with a warning.
An optional third upload, a gene annotation table (`gene_id` and `term`
columns, optional `description` and `source`; `;` separates several terms),
adds functional enrichment (`lib/scripts/rnaseq/enrichment.py`): a one-sided
Fisher's exact test of each term in the significant genes higher and lower in
the test condition, or in each gene cluster for time courses, against the
tested genes annotated in the same source, with Benjamini-Hochberg correction
per gene set and source. It writes `enrichment_results.tsv`,
`enrichment_significant.tsv` and `enrichment.pdf`. Example tables with known
enrichment are `lib/examplefiles/rnaseq/annotations.tsv` and
`timecourse_annotations.tsv` (written by `rnaseq_simulation.py --annotations`). On the website, choose "RNA-seq differential expression" on the
home page, then upload a count matrix and sample sheet (`RnaSeqController`,
pages under `/rnaseq`); the example files are linked from the upload page.
To queue the example dataset without the website, run
`docker compose run --rm web bin/rails "rnaseq:submit_example[you@example.com]"`.
The `delayed_job` worker processes jobs and the emails appear at
http://localhost:9000. `RNASEQ_ATTACHMENT_LIMIT_MB` (default 20) sets the
largest zip that is emailed; larger results send only the summary files.

#### Comparing conditions over time (B-GREAT)

A fourth experiment type, `condition_time_gp` ("Compare conditions over time
(Gaussian process test)" on the website), asks which groups of genes follow a
different course over time in a test condition than in a reference, following
B-GREAT (Tonner et al., Genome Research 2017). There is no gene-by-gene test;
the stages are (`RnaSeq::Pipeline#gp_stages`):

1. **Normalization** (`deseq2_analysis.R`): DESeq2 size factors and VST only.
2. **Gene clustering** (`cluster_genes.py`): the most variable genes (1000, or
   half of the genes if fewer; or a percent under Advanced settings), chosen
   without the condition labels, are z-scored across all samples and grouped
   with k-means.
3. **Cluster difference test** (`gp_condition_test.py`): each sample's value is
   the mean z-score of the cluster's genes. M0 fits one Gaussian process curve
   to every sample; M1 fits reference = f(t) - g(t)/2 and test = f(t) + g(t)/2,
   where f is the average course and g the difference (test - reference). The score
   is log_bf = log L(M1) - log L(M0), and its p-value comes from relabeling the
   samples (all relabelings when there are at most `--permutations`, default
   999, otherwise that many random ones), then Benjamini-Hochberg across
   clusters. `diverges_at` is the first time the difference band excludes 0.
4. Optional enrichment of each cluster, plots, and packaging as above.

All three settings below are the user's answers and are never guessed:

- **Treatment timing.** "From the start" lets the conditions differ at every
  time point. "Added at time T" (`--treatment-start T`, one time for all
  samples) counts test samples at or before T as untreated, pins the difference
  to 0 at T, and shuffles only samples after T. For a treatment that started at
  different times per culture, express time as time since treatment in the
  sample sheet.
- **Sampling design.** "Independent" (each sample its own culture) shuffles
  single samples within each time point. "Repeated" (each culture sampled at
  several times; needs a culture column) shuffles whole cultures and adds a
  per-culture offset to both models.
- **Permutations.** With few replicates there are few distinct relabelings, so
  the smallest possible p-value is limited. When every shuffled group is split
  evenly, the real labels' mirror (every label swapped) is one of the
  relabelings and scores the same, so the floor is 2 / (number of relabelings):
  with repeated sampling, 2 cultures per condition: 1/3; 3: 1/10. When it
  cannot fall below alpha, the results and README say so.

Symmetry: B-GREAT writes M1 as reference = f, test = f + g, which gives the test
condition more freedom, so swapping which condition is the reference changed
log_bf (by up to about 2 on the test datasets) and, in small designs, p. Here
the labels are coded -1/2 and +1/2 (`model_labels`), which M1's likelihood
cannot tell from their mirror, and relabelings are drawn from the samples of
the alphabetically first condition, so swapping the reference changes neither
log_bf, p, q nor the curves (`SymmetryTest`). It costs no extra fits.

#### Upload formats and labels

- **Count matrix columns.** The sample sheet decides which count columns are
  samples; every other column (chromosome, start, symbol, unused samples, ...)
  is gene information. With one such column it holds the gene IDs, as before.
  With several, the upload is kept as `counts_source.*` and a "Gene IDs" step
  (`RnaSeqController#gene_column`) lists each column with example values; only
  columns with a different value for every gene can be chosen, and nothing is
  preselected. The chosen column and the samples are then rewritten as
  `counts.tsv` (`gene_id` + samples), the only shape the analysis scripts read
  (`RnaSeq::Inputs#write_canonical_counts`). Samples can be left out of an
  analysis by leaving them out of the sample sheet.
- **Time unit.** Time-course analyses have an optional time unit (minutes,
  hours, days, or up to 20 letters of the user's own). It only labels output:
  the pipeline passes `--time-unit` to `plot_results.py` and
  `package_results.py`, so axes read "Time (hours)" (or "Time" without a unit)
  and the README says, for example, "added at time 6 hours".
- **Time labels are text.** Every script reads the `time` and `condition`
  columns of `size_factors.tsv`, `group_means_vst.tsv` and
  `cluster_profiles.tsv` as strings, so a time of `0` stays `"0"` when another
  time point is `0.5` (`DecimalTimePointsTest`).

To run the stages by hand on a results folder inside the container, in order:
`Rscript lib/scripts/rnaseq/deseq2_analysis.R --counts C --metadata M --config J --out DIR`,
then `cluster_genes.py DIR`, `gp_condition_test.py DIR [--treatment-start T] [--permutations N]`,
`enrichment.py DIR --annotations A` (optional), `plot_results.py DIR [--time-unit U]`
and `package_results.py DIR ZIP --job-number N [--time-unit U]`, each run with
`/opt/uvenv/bin/python` from `lib/scripts/rnaseq/`. The config is the DESeq2
part of the job's settings, for example
`{"schema_version":1,"experiment_type":"condition_time_gp","reference_level":"control","test_level":"treated","sampling_design":"independent"}`.

To create the first administrator, set `ADMIN_INITIAL_PASSWORD` to a unique
password of at least 12 characters before running `rails db:seed`.
`ADMIN_INITIAL_USERNAME` defaults to `admin`. Seeding preserves an existing
administrator's password.

Edit `requirements.in`, then refresh the Python lockfile in the container with:

```sh
uv pip compile --python-version 3.12 --python-platform x86_64-manylinux_2_28 \
  --upgrade --generate-hashes requirements.in -o requirements.txt
```

The PostgreSQL service is pinned to the current 16.15 patch release. Major
database upgrades require a separate data migration before changing the image
tag. Pull the updated service images with `docker compose pull`.

Uploads stay in a temporary workspace until the user submits an analysis.
Submission creates the job and moves its inputs to `private/uploads/jobs/<id>`.
Existing submitted jobs retain their previously emailed numbers. New jobs use
their database ID, assigned at submission, without a separate numbering counter.

The Docker worker schedules hourly cleanup of temporary workspaces inactive for
24 hours. When starting workers outside Docker, run
`bundle exec rake uploads:schedule_cleanup jobs:work` to enable the same cleanup.
For a manual cleanup, run `bundle exec rake uploads:cleanup_temporary`.

---

## 🚀 Features

### 1. Raw Data Plot (Per Well)
This analysis generates a growth curve for each well in the experimental design individually
(only works for 96-well plates).

### 2. Gaussian Process Plot
This analysis will generate a Gaussian Process plot for a specified experimental property (the pool by option) with one chosen condition (the subset option).

### 3.Fit Statistics
This analysis summarizes and models growth curves, generating 5 commonly-used metrics as output: AUC (Area Under Curve), Growth Rate, Carrying Capacity, Lag Time, and Doubling Time.

### 4. Heatmap Plot
This analysis will generate a heatmap with values from **Fit Statistics** for the conditions (x and y axis) chosen.

### 5. Test Hypothesis
This analysis tests differential growth between distinct experimental conditions by computing the log Bayes Factor scores and the functional difference in the OD.

### 6. Compare Parameters
This analysis compares parameters between two conditions of a variable.

---

## ⚙️ System Overview

<p align="center">
  <img src="https://gitlab.oit.duke.edu/schmid-lab/micronet-app/-/raw/final_cleanup/manuscript/workflow.png" alt="Workflow Diagram" width="600"/>
</p>

- All the AMiGA commands are executed in app\models\job.rb
- All the HTML files are in app\views
- All the controllers are in app\controllers

---


## ⚠️ Notes

### 1. Server Testing.
All Micronet analyses are currently run on the local version. Additional system testing is required before deploying to the server.

### 2. Device Memory Requirement.
Certain analyses (such as **Fit Statistics** and **Test Hypothesis**) are memory-intensive. Inadequate system memory may result in computation failures.

---


## 🤝 Acknowledgment

### 🌟This is the final product of Data+ 2025🌟

Team members: Fan Xu, Ziqi Li, James Peng, Uzoma Uwazurike Jr., Abdulrahman Alalyani.

Special thanks to:
- The Schmid Lab for project guidance and resources.
- The Duke OIT Research Computing team for infrastructure and support.
- All contributors and testers who helped improve the tool.
